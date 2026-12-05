import os
import logging
import re
from collections import defaultdict
from pathlib import Path

from django.db import IntegrityError, connection, transaction
from django.db.models.functions import Trim
from django.db.models import Q

from .models import Artist, Category, Playback, PlaybackCategory, Track, Year


logger = logging.getLogger(__name__)


def normalize_artist(value):
    return re.sub(r"^the\s+", "", value.strip(), flags=re.IGNORECASE).strip().casefold()


def normalize_title(value):
    return re.sub(r"\s*\(mono\)$", "", value.strip(), flags=re.IGNORECASE).strip().casefold()

DEFAULT_SCAN_PATHS = "\n".join(
    [f"/mnt/songs/ye olde new gold/playback/clockwheel rotation/{folder}" for folder in (
        "A power oldie", "B medium oldie", "C slow oldie", "D extra slow oldie",
        "E beatles-beachboys-elvis", "F image track", "G golden oldie",
        "J psychedelia", "K christmas-holiday",
    )] + [
        "/mnt/songs/pls/Day only",
        "/mnt/songs/pls/Night only",
    ] + [f"/mnt/songs/pls/That 80s Show/{folder}" for folder in (
        "80s AC", "80s AOR", "80s CHR", "80s Dance", "80s NW", "SAFETY",
    )]
)


def parse_scan_paths(value):
    paths = []
    seen = set()
    for line in value.splitlines():
        line = line.strip().replace("\\ ", " ")
        if not line:
            continue
        path = Path(line)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError(f"Use an absolute path without '..': {line}")
        if any("sunday" in part.casefold() for part in path.parts):
            raise ValueError(f"Sunday folders cannot be scanned: {line}")
        if str(path) in seen:
            raise ValueError(f"Duplicate scan folder: {line}")
        seen.add(str(path))
        paths.append(str(path))
    if not paths:
        raise ValueError("Add at least one scan folder.")
    return paths


def collect_scan_files(root, paths):
    root = Path(root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("The music library root is not a directory.")
    songs = defaultdict(list)
    errors = []
    ignored = 0
    resolved_folders = set()
    for folder in paths:
        directory = Path(folder).resolve(strict=True)
        if not directory.is_relative_to(root) or not directory.is_dir():
            raise ValueError(f"Scan folder is not a directory inside the music library: {folder}")
        if any("sunday" in part.casefold() for part in directory.parts):
            raise ValueError(f"Sunday folders cannot be scanned: {folder}")
        if directory in resolved_folders:
            raise ValueError(f"Scan folders resolve to the same directory: {folder}")
        resolved_folders.add(directory)
        category = directory.name
        is_eighties = any("80s" in part.casefold() for part in directory.relative_to(root).parts)
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                if path.suffix.casefold() not in (".mp3", ".wav"):
                    continue
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    errors.append(f"Not a regular file: {path}")
                    continue
                if is_eighties:
                    parts = path.stem.split(" - ", 1)
                    if len(parts) != 2:
                        errors.append(f"Unrecognized filename: {path}")
                        continue
                    artist, title = (part.strip() for part in parts)
                    year = None
                else:
                    parts = path.stem.rsplit(" - ", 2)
                    if len(parts) != 3:
                        errors.append(f"Unrecognized filename: {path}")
                        continue
                    title, artist, year_text = (part.strip() for part in parts)
                    year = int(year_text[:4]) if year_text[:4].isascii() and year_text[:4].isdigit() else None
                if not normalize_artist(artist) or not normalize_title(title):
                    errors.append(f"Missing artist or title: {path}")
                    continue
                songs[(normalize_artist(artist), normalize_title(title))].append({
                    "artist": artist, "title": title, "year": year,
                    "category": category, "filename": entry.name, "path": str(path),
                    "eighties": is_eighties,
                })
    selected = []
    for identity, copies in sorted(songs.items()):
        regular = [item for item in copies if not item["eighties"]]
        if regular:
            ignored += len(copies) - len(regular)
            copies = regular
        if len(copies) != 1:
            errors.append(f"Multiple files for {identity[0]} - {identity[1]}: " + "; ".join(
                sorted(item["path"] for item in copies)
            ))
            continue
        selected.append(copies[0])
    return selected, errors, ignored


class ScanConflict(ValueError):
    pass


def lookup_unique(model, field, value):
    rows = list(model.objects.annotate(scan_name=Trim(field)).filter(
        scan_name__iexact=value.strip(),
    ).order_by("pk")[:2])
    if len(rows) > 1:
        raise ScanConflict(f"Multiple {model._meta.db_table} entries match {value!r}.")
    if rows:
        return rows[0]
    return model.objects.create(**{field: value})


def lookup_artist(value):
    name = re.sub(r"^the\s+", "", value.strip(), flags=re.IGNORECASE).strip()
    rows = list(Artist.objects.annotate(scan_name=Trim("artist_name")).filter(
        Q(scan_name__iexact=name) | Q(scan_name__iexact=f"The {name}"),
    ).order_by("pk")[:2])
    if len(rows) > 1:
        raise ScanConflict(f"Multiple artists match {value!r} (ignoring leading 'The').")
    return rows[0] if rows else Artist.objects.create(artist_name=value)


def import_scan_song(song):
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(95001)")
        artist = lookup_artist(song["artist"])
        tracks = [
            track for track in Track.objects.select_for_update().filter(artistid=artist).order_by("pk")
            if normalize_title(track.track_name or "") == normalize_title(song["title"])
        ]
        if len(tracks) > 1:
            raise ScanConflict(f"Multiple tracks match {song['artist']} - {song['title']}.")
        category = lookup_unique(Category, "category", song["category"])
        year = None
        if song["year"] is not None and (not tracks or tracks[0].yearid_id is None):
            years = list(Year.objects.filter(year=song["year"]).order_by("pk")[:2])
            if len(years) > 1:
                raise ScanConflict(f"Multiple year entries match {song['year']}.")
            year = years[0] if years else Year.objects.create(year=song["year"])
        if not tracks:
            Track.objects.create(
                track_name=song["title"], artistid=artist, categoryid=category,
                filename=song["filename"], yearid=year,
            )
            return "created"
        track = tracks[0]
        changed = []
        if track.categoryid_id != category.pk:
            old_category = track.categoryid.category if track.categoryid_id else ""
            PlaybackCategory.objects.bulk_create([
                PlaybackCategory(playback_id=pk, category=old_category or "", inferred=True)
                for pk in Playback.objects.filter(trackid=track, category_snapshot__isnull=True).values_list("pk", flat=True)
            ], ignore_conflicts=True)
            track.categoryid = category
            changed.append("categoryid")
        if track.filename != song["filename"]:
            track.filename = song["filename"]
            changed.append("filename")
        if track.yearid_id is None and year:
            track.yearid = year
            changed.append("yearid")
        if changed:
            track.save(update_fields=changed)
            return "updated"
        return "unchanged"


def run_music_scan(root, paths, progress=None):
    paths = parse_scan_paths("\n".join(paths))
    songs, errors, ignored = collect_scan_files(root, paths)
    result = {"total": len(songs), "processed": 0, "created": 0, "updated": 0,
              "unchanged": 0, "ignored_80s": ignored, "errors": errors}
    for song in songs:
        try:
            outcome = import_scan_song(song)
        except (ScanConflict, IntegrityError) as error:
            result["errors"].append(f"{song['path']}: {error}")
            logger.warning("Skipped music scan file %s: %s", song["path"], error)
        else:
            result[outcome] += 1
        result["processed"] += 1
        if progress and (result["processed"] % 25 == 0 or result["processed"] == result["total"]):
            progress(result.copy())
    return result
