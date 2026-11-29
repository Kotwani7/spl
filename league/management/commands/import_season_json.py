import copy
import json
import re
from datetime import date
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from league.models import Innings, Match, Player, PlayerMatchStat, Team, Tournament


def clean_name(value):
    name = re.sub(r"\s+", " ", str(value or "")).strip()
    name = re.sub(
        r"\s*\(\s*(?:c|wk|vc|wkt|c\s*&\s*wk|rh[b]?|lh[b]?)\s*\)\s*",
        " ",
        name,
        flags=re.I,
    )
    return re.sub(r"\s+", " ", name).strip(" .")


def over_balls(value):
    """Convert cricket overs notation (for example, 7.4) to legal balls."""
    match = re.fullmatch(r"\s*(\d+)(?:\.(\d))?\s*", str(value or "0"))
    if not match:
        raise ValueError(f"Invalid cricket overs value: {value!r}")
    partial = int(match.group(2) or 0)
    if partial > 5:
        raise ValueError(f"Invalid partial over in cricket overs value: {value!r}")
    return int(match.group(1)) * 6 + partial


def _player_key(value):
    return clean_name(value).casefold()


def _merge_rows(existing_rows, incoming_rows):
    """Update scorecard rows by exact cleaned player name, retaining extra keys."""
    old_rows = {}
    for row in existing_rows or []:
        old_rows.setdefault(_player_key(row.get("name")), []).append(row)

    merged_rows = []
    for row in incoming_rows or []:
        choices = old_rows.get(_player_key(row.get("name")), [])
        merged = copy.deepcopy(choices.pop(0)) if choices else {}
        merged.update(copy.deepcopy(row))
        merged_rows.append(merged)
    return merged_rows


def _merge_scorecard(existing, incoming):
    """Refresh validated scorecard facts without discarding supplemental fields."""
    merged = copy.deepcopy(existing or {})
    old_innings = merged.get("innings") or []
    used = set()
    new_innings = []

    for index, source_innings in enumerate(incoming.get("innings") or []):
        source_key = _player_key(source_innings.get("team"))
        old_index = next(
            (
                i for i, old in enumerate(old_innings)
                if i not in used and _player_key(old.get("team")) == source_key
            ),
            index if index < len(old_innings) and index not in used else None,
        )
        previous = old_innings[old_index] if old_index is not None else {}
        if old_index is not None:
            used.add(old_index)
        innings = copy.deepcopy(previous)
        for key, value in source_innings.items():
            if key in {"batting", "bowling"}:
                innings[key] = _merge_rows(previous.get(key), value)
            elif value is not None:
                innings[key] = copy.deepcopy(value)
        new_innings.append(innings)

    for key, value in incoming.items():
        if key == "innings":
            merged[key] = new_innings
        elif value not in (None, ""):
            merged[key] = copy.deepcopy(value)
    return merged


@transaction.atomic
def import_season_rows(rows, season):
    """Import one season while preserving existing identities and unrelated rows."""
    tournament, _ = Tournament.objects.get_or_create(
        season=season,
        defaults={
            "name": "Sindhi Premier League",
            "venue": "Ulhasnagar",
            "is_current": False,
        },
    )

    dates = []
    for row in rows:
        if row.get("date"):
            try:
                dates.append(date.fromisoformat(row["date"]))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid match date {row.get('date')!r}") from exc
    if dates:
        source_start, source_end = min(dates), max(dates)
        if tournament.start_date is None or source_start < tournament.start_date:
            tournament.start_date = source_start
        if tournament.end_date is None or source_end > tournament.end_date:
            tournament.end_date = source_end
    source_venue = next((row.get("ground") for row in rows if row.get("ground")), None)
    if source_venue and (not tournament.venue or tournament.venue == "Ulhasnagar"):
        tournament.venue = source_venue
    tournament.description = f"Season {season} scorecard archive imported from CricHeroes."
    tournament.save(update_fields=["start_date", "end_date", "venue", "description"])

    counts = {
        "matches_created": 0,
        "matches_updated": 0,
        "players_created": 0,
        "team_links_added": 0,
        "stats_saved": 0,
        "stats_created": 0,
        "innings_saved": 0,
        "innings_created": 0,
        "identity_review": [],
    }

    teams_by_name = {
        team.name: team for team in Team.objects.filter(tournament=tournament)
    }

    def get_team(name):
        team = teams_by_name.get(name)
        if team is None:
            team, _ = Team.objects.get_or_create(
                tournament=tournament,
                name=name,
                defaults={"short_name": name[:20]},
            )
            teams_by_name[name] = team
        return team

    matches_by_url = {}
    matches_by_fallback = {}
    for old_match in Match.objects.filter(tournament=tournament).order_by("pk"):
        if old_match.cricheroes_url:
            matches_by_url.setdefault(old_match.cricheroes_url, old_match)
        matches_by_fallback.setdefault(
            (
                old_match.team_a_id,
                old_match.team_b_id,
                old_match.date,
                old_match.stage,
            ),
            old_match,
        )

    stats_by_match = {}
    for existing_stat in PlayerMatchStat.objects.filter(
        match__tournament=tournament
    ).order_by("pk"):
        stats_by_match.setdefault(existing_stat.match_id, {})[
            existing_stat.player_id
        ] = existing_stat

    innings_by_match = {}
    for existing_innings in Innings.objects.filter(
        match__tournament=tournament
    ).order_by("pk"):
        innings_by_match[
            (existing_innings.match_id, existing_innings.innings_number)
        ] = existing_innings
    live_innings_ids = set(
        Innings.objects.filter(
            match__tournament=tournament,
            deliveries__isnull=False,
        ).values_list("pk", flat=True).distinct()
    )

    player_candidates = {}
    for player in Player.objects.all():
        player_candidates.setdefault(_player_key(player.name), []).append(player)

    through_model = Player.teams.through
    linked_player_teams = set(
        through_model.objects.values_list("player_id", "team_id")
    )
    pending_player_teams = set()
    pending_stats = {}
    changed_stats = {}
    pending_innings = {}
    changed_innings = {}

    for row in rows:
        team_a_name = str(row.get("teamA") or "").strip()
        team_b_name = str(row.get("teamB") or "").strip()
        if not team_a_name or not team_b_name:
            raise ValueError(f"Match {row.get('id')}: team names are required")

        team_a = get_team(team_a_name)
        team_b = get_team(team_b_name)

        match_date = date.fromisoformat(row["date"]) if row.get("date") else None
        match_id = str(row.get("id") or "").strip()
        cricheroes_url = f"https://cricheroes.com/match/{match_id}" if match_id else ""
        fallback_key = (
            team_a.pk,
            team_b.pk,
            match_date,
            row.get("stage", ""),
        )
        result_text = str(row.get("result") or "").strip()
        winner = None
        if result_text:
            if result_text.casefold().startswith(team_a.name.casefold()):
                winner = team_a
            elif result_text.casefold().startswith(team_b.name.casefold()):
                winner = team_b

        existing = (
            matches_by_url.get(cricheroes_url)
            if cricheroes_url
            else matches_by_fallback.get(fallback_key)
        )

        existing_scorecard = existing.full_scorecard if existing else {}
        incoming_scorecard = {
            "innings": row.get("innings", []),
            "source_pdf": row.get("sourcePdf", ""),
        }
        defaults = {
            "match_number": (
                row.get("matchNumber")
                if row.get("matchNumber") is not None
                else (existing.match_number if existing else None)
            ),
            "date": match_date or (existing.date if existing else None),
            "stage": row.get("stage") or (existing.stage if existing else ""),
            "team_a": team_a,
            "team_b": team_b,
            "winner": winner or (existing.winner if existing else None),
            "result_text": result_text or (existing.result_text if existing else ""),
            "status": "completed" if result_text else (existing.status if existing else "scheduled"),
            "ground": row.get("ground") or (existing.ground if existing else ""),
            "toss": row.get("toss") or (existing.toss if existing else ""),
            "scorecard_text": row.get("scorecardText") or (existing.scorecard_text if existing else ""),
            "score_summaries": row.get("totals") or (existing.score_summaries if existing else []),
            "best_batters": row.get("bestBatters") or (existing.best_batters if existing else []),
            "best_bowlers": row.get("bestBowlers") or (existing.best_bowlers if existing else []),
            "full_scorecard": _merge_scorecard(existing_scorecard, incoming_scorecard),
        }
        if existing:
            previous_fallback_key = (
                existing.team_a_id,
                existing.team_b_id,
                existing.date,
                existing.stage,
            )
            if matches_by_fallback.get(previous_fallback_key) is existing:
                matches_by_fallback.pop(previous_fallback_key, None)
            for field, value in defaults.items():
                setattr(existing, field, value)
            existing.save(update_fields=list(defaults))
            match = existing
            created = False
        else:
            match = Match.objects.create(
                tournament=tournament,
                cricheroes_url=cricheroes_url,
                **defaults,
            )
            created = True
        counts["matches_created" if created else "matches_updated"] += 1
        if cricheroes_url:
            matches_by_url[cricheroes_url] = match
        matches_by_fallback[fallback_key] = match

        resolved_players = {}

        def get_player(raw_name, team=None):
            name = clean_name(raw_name)
            if not name or name.casefold() in {"deleted user", "cricheroes deleted user"}:
                return None
            key = name.casefold()
            if key in resolved_players:
                return resolved_players[key]

            candidates = player_candidates.get(key, [])
            player = candidates[0] if len(candidates) == 1 else None
            if len(candidates) > 1:
                candidate_ids = [candidate.pk for candidate in candidates]
                current_match_stats = stats_by_match.get(match.pk, {})
                match_candidates = {
                    candidate_id
                    for candidate_id in candidate_ids
                    if candidate_id in current_match_stats
                }
                if len(match_candidates) == 1:
                    selected_id = next(iter(match_candidates))
                    player = next(p for p in candidates if p.pk == selected_id)
                elif len(match_candidates) > 1:
                    player = None
                elif team is not None:
                    team_candidates = [
                        candidate for candidate in candidates
                        if (candidate.pk, team.pk) in linked_player_teams
                    ]
                    if len(team_candidates) == 1:
                        player = team_candidates[0]
                if player is None and not match_candidates:
                    raw_key = str(raw_name or "").strip().casefold()
                    exact_candidates = [
                        candidate for candidate in candidates
                        if candidate.name.strip().casefold() == raw_key
                    ]
                    if len(exact_candidates) == 1:
                        player = exact_candidates[0]
                if player is None:
                    review_item = (str(row.get("sourcePdf") or ""), name)
                    if review_item not in counts["identity_review"]:
                        counts["identity_review"].append(review_item)
                    resolved_players[key] = None
                    return None
            if player is None:
                player = Player.objects.create(name=name)
                player_candidates.setdefault(key, []).append(player)
                counts["players_created"] += 1
            resolved_players[key] = player
            return player

        def team_for(name):
            normalized = str(name or "").strip().casefold()
            if normalized == team_a.name.casefold():
                return team_a
            if normalized == team_b.name.casefold():
                return team_b
            return None

        # Historical scorecards contain innings aggregates, not ball-by-ball events.
        for innings_number, innings_data in enumerate(row.get("innings", []), start=1):
            batting_team = team_for(innings_data.get("team"))
            if batting_team is None:
                continue
            bowling_team = team_b if batting_team.pk == team_a.pk else team_a
            innings_key = (match.pk, innings_number)
            current_innings = innings_by_match.get(innings_key)
            # Preserve live scoring data if deliveries have already been recorded.
            if current_innings and current_innings.pk in live_innings_ids:
                continue
            innings_created = current_innings is None
            if innings_created:
                current_innings = Innings(
                    match=match,
                    innings_number=innings_number,
                )
                innings_by_match[innings_key] = current_innings
                pending_innings[innings_key] = current_innings
            current_innings.batting_team = batting_team
            current_innings.bowling_team = bowling_team
            current_innings.total_runs = int(innings_data.get("runs") or 0)
            current_innings.wickets = int(innings_data.get("wickets") or 0)
            current_innings.legal_balls = over_balls(innings_data.get("overs"))
            if current_innings.pk:
                changed_innings[current_innings.pk] = current_innings
            counts["innings_saved"] += 1
            counts["innings_created"] += int(innings_created)

        stats = {}

        def stat_for(player, team):
            if not player or not team:
                return None
            stat = stats.get(player.pk)
            if stat is None:
                stat = {
                    "player": player,
                    "team": team,
                    "runs": 0,
                    "balls_faced": 0,
                    "fours": 0,
                    "sixes": 0,
                    "batting_dismissed": False,
                    "bowling_overs": "",
                    "_bowling_balls": 0,
                    "bowling_runs": 0,
                    "wickets": 0,
                    "dot_balls": 0,
                    "bowling_maidens": 0,
                    "played_in_squad": False,
                }
                stats[player.pk] = stat
            if stat["team"].pk != team.pk:
                stat["team"] = team
            return stat

        for squad in row.get("squads", []):
            squad_team = team_for(squad.get("team"))
            if squad_team is None:
                continue
            for raw_name in squad.get("players", []):
                stat = stat_for(get_player(raw_name, squad_team), squad_team)
                if stat is not None:
                    stat["played_in_squad"] = True

        for innings_data in row.get("innings", []):
            batting_team = team_for(innings_data.get("team"))
            bowling_team = team_b if batting_team and batting_team.pk == team_a.pk else team_a if batting_team else None
            for batter in innings_data.get("batting", []):
                stat = stat_for(get_player(batter.get("name"), batting_team), batting_team)
                if stat is None:
                    continue
                stat["runs"] += int(batter.get("runs") or 0)
                stat["balls_faced"] += int(batter.get("balls") or 0)
                stat["fours"] += int(batter.get("fours") or 0)
                stat["sixes"] += int(batter.get("sixes") or 0)
                status = str(batter.get("status") or "").strip().casefold()
                if status and "not out" not in status and status not in ("did not bat", "absent hurt"):
                    stat["batting_dismissed"] = True
            for bowler in innings_data.get("bowling", []):
                stat = stat_for(get_player(bowler.get("name"), bowling_team), bowling_team)
                if stat is None:
                    continue
                stat["_bowling_balls"] += over_balls(bowler.get("overs"))
                stat["bowling_runs"] += int(bowler.get("runs") or 0)
                stat["wickets"] += int(bowler.get("wickets") or 0)
                stat["dot_balls"] += int(bowler.get("dot_balls") or 0)
                stat["bowling_maidens"] += int(bowler.get("maidens") or 0)

        for stat in stats.values():
            player = stat.pop("player")
            team = stat.pop("team")
            balls = stat.pop("_bowling_balls", 0)
            stat["bowling_overs"] = f"{balls // 6}.{balls % 6}"
            team_link = (player.pk, team.pk)
            if team_link not in linked_player_teams:
                linked_player_teams.add(team_link)
                pending_player_teams.add(team_link)
                counts["team_links_added"] += 1

            match_stats = stats_by_match.setdefault(match.pk, {})
            stat_object = match_stats.get(player.pk)
            if stat_object is None:
                stat_object = PlayerMatchStat(
                    match=match,
                    player=player,
                    team=team,
                    **stat,
                )
                match_stats[player.pk] = stat_object
                pending_stats[(match.pk, player.pk)] = stat_object
                stat_created = True
            else:
                stat_object.team = team
                for field, value in stat.items():
                    setattr(stat_object, field, value)
                if stat_object.pk:
                    changed_stats[stat_object.pk] = stat_object
                stat_created = False
            counts["stats_saved"] += 1
            counts["stats_created"] += int(stat_created)

    stat_fields = [
        "team",
        "runs",
        "balls_faced",
        "fours",
        "sixes",
        "batting_dismissed",
        "bowling_overs",
        "bowling_runs",
        "wickets",
        "dot_balls",
        "bowling_maidens",
        "played_in_squad",
    ]
    if pending_stats:
        PlayerMatchStat.objects.bulk_create(
            list(pending_stats.values()), batch_size=500
        )
    if changed_stats:
        PlayerMatchStat.objects.bulk_update(
            list(changed_stats.values()), stat_fields, batch_size=500
        )
    if pending_innings:
        Innings.objects.bulk_create(
            list(pending_innings.values()), batch_size=500
        )
    if changed_innings:
        Innings.objects.bulk_update(
            list(changed_innings.values()),
            ["batting_team", "bowling_team", "total_runs", "wickets", "legal_balls"],
            batch_size=500,
        )
    if pending_player_teams:
        through_model.objects.bulk_create(
            [
                through_model(player_id=player_id, team_id=team_id)
                for player_id, team_id in pending_player_teams
            ],
            ignore_conflicts=True,
            batch_size=500,
        )

    return counts


class Command(BaseCommand):
    help = "Import a season JSON archive, reusing existing teams, players, matches, and statistics."

    def add_arguments(self, parser):
        parser.add_argument("--file", required=True)
        parser.add_argument("--season", type=int, required=True)

    def handle(self, *args, **options):
        path = Path(options["file"])
        if not path.exists():
            raise CommandError(f"File not found: {path}")
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CommandError(f"Invalid JSON: {exc}") from exc
        if not isinstance(rows, list):
            raise CommandError("Expected a JSON array of match records.")

        counts = import_season_rows(rows, options["season"])
        for filename, player_name in counts["identity_review"]:
            self.stderr.write(
                self.style.WARNING(
                    f"{filename or 'Scorecard'}: {player_name} has multiple existing player IDs "
                    "with match statistics; that player aggregate was left unchanged for review."
                )
            )
        self.stdout.write(
            self.style.SUCCESS(
                f"Season {options['season']}: {counts['matches_created']} matches created, "
                f"{counts['matches_updated']} updated; {counts['players_created']} players created; "
                f"{counts['team_links_added']} team links added; {counts['stats_saved']} "
                f"player-match records saved ({counts['stats_created']} new); "
                f"{counts['innings_saved']} innings totals saved ({counts['innings_created']} new)."
            )
        )
