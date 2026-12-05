from django.shortcuts import render

# Create your views here.

from django.http import FileResponse, HttpResponse, JsonResponse, StreamingHttpResponse


#def index(request):
#    return HttpResponse("Hello, world. You're at the log viewer index.")

from datetime import datetime, timedelta
import csv
from html.parser import HTMLParser
import logging
import os
from pathlib import Path
import re
import stat
from kombu.exceptions import KombuError

from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.db import IntegrityError

from .models import (
    Playback, Track, Artist, Log, RdsDisplayState, AnnouncementVoice, UtilitySettings, MusicScanSettings,
)
from .forms import (
    TrackDisplayForm, ArtistDisplayForm, RdsOverrideForm, CategoryAudioForm,
    SpeechSelectionForm, ArtistAudioForm, AnnouncementShiftForm, MusicScanForm,
)
from .tables import PlaybackTable, TracksTable, ArtistsTable, LogTable
from .audio import (
    EIGHTIES_SHOW_PROVIDER, EIGHTIES_SHOW_VOICE, announcement_path, regenerate_audio,
    spoken_names, SPEECH_PROVIDERS, SPEECH_VOICES,
    SPEECH_VOICE_GENDERS, LEGACY_MICROSOFT_VOICES, validate_speech_options,
)
from .tasks import (
    regenerate_artist_audio, regenerate_single_audio, generate_category_audio,
    generate_voice_preview, preview_tracks, scan_music_catalog,
)
from .filters import ArtistFilter, TrackFilter, PlaybackFilter
from .music_overlap import MUSIC_LIBRARY_FOLDERS, find_track_audio, scan_music_overlap
from .music_scan import DEFAULT_SCAN_PATHS, parse_scan_paths
from django.conf import settings as django_settings

import django_filters
from django_filters.views import FilterView
from django_tables2.views import SingleTableMixin
from django.views.generic import TemplateView
from django_tables2.export.views import ExportMixin
from django_tables2.paginators import LazyPaginator
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.views.decorators.cache import never_cache
from django.db import models
from django.db.models import Value
from django.db.models.functions import Coalesce, NullIf
from django.utils import timezone

from django_filters import FilterSet

from celery.result import AsyncResult
from kvwjlogs.celery import app

fourweeksago = datetime.now() - timedelta(days=29)
fourweeksago_str = fourweeksago.strftime('%Y-%m-%d')


class AudioRange:
    def __init__(self, audio, length):
        self.audio = audio
        self.remaining = length

    def __iter__(self):
        return self

    def __next__(self):
        if not self.remaining:
            raise StopIteration
        chunk = self.audio.read(min(65536, self.remaining))
        if not chunk:
            raise OSError("The audio file ended before the requested range.")
        self.remaining -= len(chunk)
        return chunk

    def close(self):
        self.audio.close()


@require_http_methods(["GET", "HEAD"])
@never_cache
def track_audio(request, pk):
    track = get_object_or_404(Track.objects.select_related("categoryid"), pk=pk)
    try:
        path = find_track_audio(
            django_settings.MUSIC_LIBRARY_ROOT, track.filename,
            track.categoryid.category if track.categoryid_id else None,
        )
        audio = path.open("rb")
    except ValueError as error:
        logging.getLogger(__name__).warning("Cannot identify audio for track %s: %s", pk, error)
        return JsonResponse({"error": str(error)}, status=409)
    except FileNotFoundError:
        logging.getLogger(__name__).warning("Audio file or library is missing for track %s.", pk)
        return JsonResponse({"error": "The music library or track file is missing."}, status=404)
    except OSError:
        logging.getLogger(__name__).exception("Could not read music for track %s.", pk)
        return JsonResponse({"error": "Could not read the music library. Check the mount and permissions."}, status=503)

    return stream_mp3(request, audio, f"track {pk}", "Could not stream the music file.")


def stream_mp3(request, audio, description, error_message="Could not stream the audio file."):
    try:
        size = os.fstat(audio.fileno()).st_size
        start, end = 0, size - 1
        requested_range = request.headers.get("Range") if request.method == "GET" else None
        if requested_range:
            match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", requested_range)
            if match and any(match.groups()):
                first, last = match.groups()
                if first:
                    start = int(first)
                    end = min(int(last), end) if last else end
                else:
                    start = max(0, size - int(last))
            if not match or not any(match.groups()) or start > end or start >= size:
                audio.close()
                response = HttpResponse(status=416)
                response["Content-Range"] = f"bytes */{size}"
                return response
        length = max(0, end - start + 1)
        if request.method == "HEAD":
            audio.close()
            response = HttpResponse(content_type="audio/mpeg")
        elif requested_range:
            audio.seek(start)
            response = StreamingHttpResponse(AudioRange(audio, length), content_type="audio/mpeg")
        else:
            response = FileResponse(audio, content_type="audio/mpeg")
        if requested_range:
            response.status_code = 206
            response["Content-Range"] = f"bytes {start}-{end}/{size}"
        response["Content-Length"] = str(length)
        response["Accept-Ranges"] = "bytes"
        response["X-Content-Type-Options"] = "nosniff"
        return response
    except (OSError, ValueError):
        audio.close()
        logging.getLogger(__name__).exception("Could not stream audio for %s.", description)
        return JsonResponse({"error": error_message}, status=503)


REPORT_AUDIO = (
    ("news", "News", (
        ("bulletin", "FSN Bulletin", "FSNBulletin~0.mp3"),
        ("world-news", "FSN World News", "FSNWorldNews~0.mp3"),
    )),
    ("weather", "Morning weather", (
        ("morning-1", "Morning weather 1", "morning/am weather 1~0.mp3"),
        ("morning-2", "Morning weather 2", "morning/am weather 2~0.mp3"),
        ("morning-3", "Morning weather 3", "morning/am weather 3~0.mp3"),
    )),
    ("weather", "Evening weather", (
        ("evening-1", "Evening weather 1", "evening/pm weather 1~0.mp3"),
        ("evening-2", "Evening weather 2", "evening/pm weather 2~0.mp3"),
        ("evening-3", "Evening weather 3", "evening/pm weather 3~0.mp3"),
    )),
)


def report_audio_path(root, relative):
    root = Path(root).resolve(strict=True)
    path = (root / relative).resolve(strict=True)
    if not path.is_relative_to(root) or not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("Report audio is not a regular file inside its configured root.")
    return path


class WeatherTextParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)


@require_GET
@never_cache
def time_temperature_page(request):
    return render(request, "logviewer/time_temperature.html")


@require_GET
@never_cache
def current_temperature(request):
    try:
        path = report_audio_path(django_settings.WEATHER_REPORT_ROOT, "zara_weather.htm")
        with path.open("rb") as weather:
            data = weather.read(65537)
        if len(data) > 65536:
            raise ValueError("Weather file is too large.")
        parser = WeatherTextParser()
        parser.feed(data.decode("utf-8-sig"))
        parser.close()
        matches = re.findall(
            r"(?im)^[ \t]*Temperature:[ \t]*([+-]?\d+(?:\.\d+)?)[ \t]*$",
            "".join(parser.parts),
        )
        if len(matches) != 1:
            raise ValueError("Weather file must contain one valid temperature.")
    except (OSError, UnicodeError, ValueError):
        logging.getLogger(__name__).exception("Could not read the current weather temperature.")
        return JsonResponse({"error": "Temperature unavailable. Check the weather file and mount."}, status=503)
    return JsonResponse({"temperature": matches[0]})


@require_GET
@never_cache
def reports_audio_page(request):
    groups = []
    for kind, title, files in REPORT_AUDIO:
        root = django_settings.NEWS_REPORT_ROOT if kind == "news" else django_settings.WEATHER_REPORT_ROOT
        items = []
        for key, label, relative in files:
            try:
                path = report_audio_path(root, relative)
                modified = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.get_current_timezone())
                error = None
            except FileNotFoundError:
                modified = None
                error = "File or mount not found."
            except (OSError, ValueError):
                logging.getLogger(__name__).exception("Could not inspect report audio %s.", key)
                modified = None
                error = "File unavailable; check the mount and permissions."
            items.append({"key": key, "label": label, "modified": modified, "error": error})
        groups.append({"title": title, "items": items})
    return render(request, "logviewer/reports_audio.html", {"groups": groups})


@require_http_methods(["GET", "HEAD"])
@never_cache
def reports_audio_file(request, key):
    for kind, _, files in REPORT_AUDIO:
        for file_key, _, relative in files:
            if key == file_key:
                root = django_settings.NEWS_REPORT_ROOT if kind == "news" else django_settings.WEATHER_REPORT_ROOT
                try:
                    audio = report_audio_path(root, relative).open("rb")
                except FileNotFoundError:
                    logging.getLogger(__name__).warning("Report audio file or mount missing: %s.", key)
                    return JsonResponse({"error": "Report file or mount not found."}, status=404)
                except (OSError, ValueError):
                    logging.getLogger(__name__).exception("Could not read report audio %s.", key)
                    return JsonResponse({"error": "Report file unavailable; check the mount and permissions."}, status=503)
                return stream_mp3(request, audio, f"report {key}")
    return JsonResponse({"error": "Unknown report."}, status=404)


@require_http_methods(["GET", "POST"])
@never_cache
def music_overlap_report(request):
    report = None
    error = None
    status = 200
    if request.method == "POST":
        try:
            report = scan_music_overlap(
                django_settings.MUSIC_LIBRARY_ROOT,
                Track.objects.select_related("artistid", "categoryid").iterator(),
            )
        except OSError:
            logging.getLogger(__name__).exception("Could not scan the music library.")
            error = "Could not scan the music library. Check the share mount and permissions."
            status = 503
        if request.POST.get("format") == "csv" and report is not None:
            if report["errors"]:
                error = "Some files have ambiguous database matches or unrecognized filenames. Resolve them before downloading a complete report."
                status = 422
            else:
                response = HttpResponse(content_type="text/csv")
                response["Content-Disposition"] = 'attachment; filename="80s-category-overlap.csv"'
                writer = csv.writer(response)
                writer.writerow(["Artist", "Song", "80s file paths", "Other category file paths"])
                for song in report["songs"]:
                    cells = [
                        song["artist"], song["title"],
                        "\n".join(song["eighties_paths"]), "\n".join(song["other_paths"]),
                    ]
                    writer.writerow([
                        "'" + cell if cell.lstrip().startswith(("=", "+", "-", "@")) else cell
                        for cell in cells
                    ])
                return response
    return render(request, "logviewer/music_overlap_report.html", {
        "report": report, "error": error, "root": django_settings.MUSIC_LIBRARY_ROOT,
        "music_folders": MUSIC_LIBRARY_FOLDERS,
    }, status=status)


@require_http_methods(["GET", "POST"])
@never_cache
def music_scan_page(request, task_id=None):
    settings, _ = MusicScanSettings.objects.get_or_create(pk=1, defaults={"paths": DEFAULT_SCAN_PATHS})
    form = MusicScanForm(initial={"paths": settings.paths})
    status = 200
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "save":
            form = MusicScanForm(request.POST)
            if form.is_valid():
                settings.paths = form.cleaned_data["paths"]
                settings.save(update_fields=["paths"])
                return redirect(reverse("music-scan") + "?saved=1")
        elif action == "scan":
            try:
                paths = parse_scan_paths(settings.paths)
                task = scan_music_catalog.delay(paths)
            except ValueError as error:
                form = MusicScanForm({"paths": settings.paths})
                form.is_valid()
                form.add_error("paths", str(error))
                status = 400
            except KombuError:
                logging.getLogger(__name__).exception("Could not queue music scan.")
                form = MusicScanForm({"paths": settings.paths})
                form.is_valid()
                form.add_error(None, "Could not start the scan. Check the Celery broker.")
                status = 503
            else:
                return redirect("music-scan-progress", task_id=task.id)
        else:
            return HttpResponse("Invalid scan action.", status=400)
    return render(request, "logviewer/music_scan.html", {
        "form": form, "task_id": task_id, "saved": request.GET.get("saved") == "1",
    }, status=status)


@require_http_methods(["GET", "POST"])
def category_audio(request, task_id=None):
    form = CategoryAudioForm(request.POST if request.method == "POST" else None)
    status = 200
    if request.method == "POST" and form.is_valid():
        try:
            task = generate_category_audio.delay(
                form.cleaned_data["category"].pk,
                form.cleaned_data["variants"],
                form.cleaned_data["mode"],
                provider=form.cleaned_data["provider"],
                voice=form.cleaned_data["voice"],
            )
        except KombuError:
            logging.getLogger(__name__).exception("Could not queue category audio generation")
            form.add_error(None, "Could not start generation. Check the Celery broker and try again.")
            status = 503
        else:
            return redirect("category-audio-progress", task_id=task.id)
    return render(
        request,
        "logviewer/category_audio.html",
        {"form": form, "task_id": task_id, "speech_voices": SPEECH_VOICES},
        status=status,
    )


def preview_track_id(value):
    if not value or not value.isascii() or not value.isdecimal() or len(value) > 19:
        raise ValueError("Invalid preview track ID.")
    track_id = int(value)
    if not 1 <= track_id <= 9223372036854775807:
        raise ValueError("Invalid preview track ID.")
    return track_id


@require_GET
@never_cache
def random_preview_track(request):
    exclude = request.GET.get("exclude")
    tracks = preview_tracks()
    if exclude is not None:
        try:
            track_id = preview_track_id(exclude)
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        tracks = tracks.exclude(pk=track_id)
    track = tracks.order_by("?").first()
    if track is None:
        message = (
            "No other tracks with a title and artist are available."
            if exclude is not None
            else "No tracks with a title and artist are available for voice previews."
        )
        return JsonResponse({"error": message}, status=404)
    return JsonResponse({
        "track_id": str(track.pk), "track_title": track.display_name,
        "track_artist": track.artistid.display_name,
    })


@require_POST
def voice_preview(request):
    provider = request.POST.get("provider", "")
    voice = request.POST.get("voice", "")
    try:
        validate_speech_options(provider, voice)
        track_id = request.POST.get("track_id")
        if track_id is not None:
            track_id = preview_track_id(track_id)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    try:
        if track_id is None:
            task = generate_voice_preview.delay(provider, voice)
        else:
            task = generate_voice_preview.delay(provider, voice, track_id=track_id)
    except KombuError:
        logging.getLogger(__name__).exception("Could not queue voice preview")
        return JsonResponse({"error": "Could not start preview. Check the Celery broker."}, status=503)
    return JsonResponse({"task_id": task.id})


@require_http_methods(["GET", "POST"])
def utility_settings(request):
    settings, _ = UtilitySettings.objects.get_or_create(pk=1)
    section = request.POST.get("section", "voices") if request.method == "POST" else None
    if section not in (None, "voices", "shifts"):
        return HttpResponse("Invalid settings section.", status=400)
    data = request.POST if section == "voices" else None
    female_form = SpeechSelectionForm(data, prefix="female", gender="female", initial={
        "provider": settings.track_speech_provider, "voice": settings.track_speech_voice,
    })
    male_form = SpeechSelectionForm(data, prefix="male", gender="male", initial={
        "provider": settings.male_track_speech_provider, "voice": settings.male_track_speech_voice,
    })
    second_male_form = SpeechSelectionForm(data, prefix="male_2", gender="male", initial={
        "provider": settings.second_male_track_speech_provider,
        "voice": settings.second_male_track_speech_voice,
    })
    shift_form = AnnouncementShiftForm(
        request.POST if section == "shifts" else None,
        initial={
            "female_shift_start": settings.female_shift_start,
            "male_shift_start": settings.male_shift_start,
            "second_male_shift_start": settings.second_male_shift_start,
            "eighties_show_start": settings.eighties_show_start,
            "eighties_show_end": settings.eighties_show_end,
        },
    )
    if section == "voices":
        if all([female_form.is_valid(), male_form.is_valid(), second_male_form.is_valid()]):
            settings.track_speech_provider = female_form.cleaned_data["provider"]
            settings.track_speech_voice = female_form.cleaned_data["voice"]
            settings.male_track_speech_provider = male_form.cleaned_data["provider"]
            settings.male_track_speech_voice = male_form.cleaned_data["voice"]
            settings.second_male_track_speech_provider = second_male_form.cleaned_data["provider"]
            settings.second_male_track_speech_voice = second_male_form.cleaned_data["voice"]
            settings.save(update_fields=[
                "track_speech_provider", "track_speech_voice",
                "male_track_speech_provider", "male_track_speech_voice",
                "second_male_track_speech_provider", "second_male_track_speech_voice",
            ])
            return redirect(f"{reverse('utility-settings')}?saved=1")
    elif section == "shifts" and shift_form.is_valid():
        settings.female_shift_start = shift_form.cleaned_data["female_shift_start"]
        settings.male_shift_start = shift_form.cleaned_data["male_shift_start"]
        settings.second_male_shift_start = shift_form.cleaned_data["second_male_shift_start"]
        settings.eighties_show_start = shift_form.cleaned_data["eighties_show_start"]
        settings.eighties_show_end = shift_form.cleaned_data["eighties_show_end"]
        settings.save(update_fields=[
            "female_shift_start", "male_shift_start", "second_male_shift_start",
            "eighties_show_start", "eighties_show_end",
        ])
        return redirect(f"{reverse('utility-settings')}?saved=1")
    invalid_saved = False
    if section != "voices":
        try:
            validate_speech_options(settings.track_speech_provider, settings.track_speech_voice, gender="female")
            validate_speech_options(settings.male_track_speech_provider, settings.male_track_speech_voice, gender="male")
            validate_speech_options(settings.second_male_track_speech_provider, settings.second_male_track_speech_voice, gender="male")
        except ValueError:
            invalid_saved = True
    choices = {
        gender: {
            provider: [
                (voice, label) for voice, label in voices
                if SPEECH_VOICE_GENDERS[provider][voice] == gender
            ]
            for provider, voices in SPEECH_VOICES.items()
        }
        for gender in ("female", "male")
    }
    return render(request, "logviewer/utility_settings.html", {
        "female_form": female_form,
        "male_form": male_form,
        "second_male_form": second_male_form,
        "shift_form": shift_form,
        "gender_voice_choices": choices,
        "invalid_saved": invalid_saved,
        "saved": request.method == "GET" and request.GET.get("saved") == "1",
    })


@require_http_methods(["GET", "POST"])
def rds_override(request):
    state, _ = RdsDisplayState.objects.get_or_create(pk=1)

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "clear":
            state.override_text = None
            state.override_lifetime = RdsDisplayState.UNTIL_CLEARED
            state.save(update_fields=["override_text", "override_lifetime", "updated_at"])
            return redirect("rds-override")

        form = RdsOverrideForm(request.POST)
        if action == "set" and form.is_valid():
            state.override_text = form.cleaned_data["text"]
            state.override_lifetime = form.cleaned_data["lifetime"]
            state.save(update_fields=["override_text", "override_lifetime", "updated_at"])
            return redirect("rds-override")

        if action != "set":
            form.add_error(None, "Invalid action.")
    else:
        form = RdsOverrideForm(
            initial={
                "lifetime": (
                    state.override_lifetime
                    if state.override_text
                    else RdsDisplayState.UNTIL_NEXT_SONG
                )
            }
        )

    return render(
        request,
        "logviewer/rds_override.html",
        {"form": form, "state": state},
    )


@require_GET
def rds_display_status(request):
    state, _ = RdsDisplayState.objects.get_or_create(pk=1)
    return JsonResponse(
        {
            "current_text": state.current_text,
            "override_text": state.override_text,
            "override_lifetime": state.override_lifetime,
        }
    )


def voice_set_settings(settings, voice_set):
    if voice_set == "eighties":
        return EIGHTIES_SHOW_PROVIDER, EIGHTIES_SHOW_VOICE, "female"
    prefix, gender = {
        "female": ("track_speech_", "female"),
        "male": ("male_track_speech_", "male"),
        "male_2": ("second_male_track_speech_", "male"),
    }[voice_set]
    return getattr(settings, prefix + "provider"), getattr(settings, prefix + "voice"), gender


@require_POST
def start_single_audio(request, pk, num):
    track = get_object_or_404(Track, pk=pk)

    if num not in range(1, 17):
        return JsonResponse(
            {"error": "Invalid announcement number."},
            status=400,
        )

    if (num - 1) % 4 + 1 in (3, 4) and not track.yearid_id:
        return JsonResponse(
            {"error": f"Announcement {num} requires a track year."},
            status=400,
        )

    settings, _ = UtilitySettings.objects.get_or_create(pk=1)
    voice_set = ("female", "male", "male_2", "eighties")[(num - 1) // 4]
    provider, voice, gender = voice_set_settings(settings, voice_set)
    try:
        validate_speech_options(provider, voice, gender=gender)
    except ValueError:
        logging.getLogger(__name__).error("Invalid track speech settings")
        return JsonResponse(
            {"error": "Invalid track speech settings. Update them in Utilities > Settings."},
            status=503,
        )
    task = regenerate_single_audio.delay(
        track.pk, num, provider=provider, voice=voice,
    )

    return JsonResponse({"task_id": task.id})

@require_POST
def regenerate_artist_audio_start(request, pk):
    artist = get_object_or_404(Artist, pk=pk)
    form = ArtistAudioForm(
        request.POST,
        include_eighties=artist.track_set.filter(categoryid__category__icontains="80s").exists(),
    )
    if not form.is_valid():
        return JsonResponse({
            "error": "Select a voice set, at least one announcement variety, and a valid generation mode.",
        }, status=400)
    voice_set = form.cleaned_data["voice_set"]
    settings, _ = UtilitySettings.objects.get_or_create(pk=1)
    provider, voice, gender = voice_set_settings(settings, voice_set)
    try:
        validate_speech_options(provider, voice, gender=gender)
    except ValueError:
        logging.getLogger(__name__).error("Invalid artist speech settings")
        return JsonResponse({"error": "Invalid speech settings. Update them in Utilities > Settings."}, status=503)
    offset = {"female": 0, "male": 4, "male_2": 8, "eighties": 12}[voice_set]
    task = regenerate_artist_audio.delay(
        artist.pk, variants=[num + offset for num in form.cleaned_data["variants"]],
        provider=provider, voice=voice, mode=form.cleaned_data["mode"],
    )

    return JsonResponse({"task_id": task.id})

@require_GET
def audio_task_status(request, task_id):
    task = AsyncResult(task_id, app=app)

    response = {
        "state": task.state,
    }

    if task.state == "PROGRESS":
        response["progress"] = task.info
    elif task.state == "SUCCESS":
        response["result"] = task.result
    elif task.state == "FAILURE":
        response["error"] = str(task.result)

    return JsonResponse(response)

@require_GET
def regenerate_artist_audio_status(request, task_id):
    task = AsyncResult(task_id)

    if task.state == "PROGRESS":
        return JsonResponse({
            "state": task.state,
            **task.info,
        })

    if task.state == "SUCCESS":
        return JsonResponse({
            "state": task.state,
            **task.result,
        })

    if task.state == "FAILURE":
        return JsonResponse({
            "state": task.state,
            "error": "The regeneration job failed.",
        })

    return JsonResponse({"state": task.state})

class PerPageMixin:
    page_sizes = {
        "100": 100,
        "250": 250,
        "500": 500,
        "1000": 1000,
        "12000": 12000,
    }

    def get_table_pagination(self, table):
        pagination = super().get_table_pagination(table).copy()

        requested = self.request.GET.get("per_page", "250")
        pagination["per_page"] = self.page_sizes.get(requested, 250)

        return pagination

class FilteredPlaybackListView(PerPageMixin, ExportMixin, SingleTableMixin, FilterView):
    model = Playback
    table_class = PlaybackTable
    template_name = 'logviewer/playback.html'
    filterset_class = PlaybackFilter

    exclude_columns = ("announcements",)

    table_pagination = {
        'per_page': 250,
        'paginator_class': LazyPaginator,
    }

    def get_queryset(self):
        qs = super().get_queryset()

        return qs.select_related(
            "trackid",
            "trackid__artistid",
            "trackid__categoryid",
            "trackid__yearid",
            "category_snapshot",
        ).annotate(
            playback_category=Coalesce(
                "category_snapshot__category", "trackid__categoryid__category",
                Value("", output_field=models.TextField()),
            ),
            artist_sort_name=Coalesce(
                NullIf(
                    "trackid__artistid__artist_display_name",
                    Value("", output_field=models.TextField()),
                ),
                "trackid__artistid__artist_name",
                Value("", output_field=models.TextField()),
                output_field=models.TextField(),
            )
        ).order_by("-date", "-timestamp")

    def get_table_kwargs(self):
        kwargs = super().get_table_kwargs()
        kwargs["request"] = self.request
        return kwargs
    
class FilteredTrackListView(PerPageMixin, ExportMixin, SingleTableMixin, FilterView):
    model = Track
    table_class = TracksTable
    template_name = 'logviewer/tracks.html'
    filterset_class = TrackFilter

    table_pagination = {
        'per_page': 250,
        'paginator_class': LazyPaginator,
    }

    def get_queryset(self):
        qs = super().get_queryset()

        return qs.select_related(
            "artistid",
            "categoryid",
            "yearid",
        ).annotate(
            artist_sort_name=Coalesce(
                NullIf(
                    "artistid__artist_display_name",
                    Value("", output_field=models.TextField()),
                ),
                "artistid__artist_name",
                Value("", output_field=models.TextField()),
                output_field=models.TextField(),
            ),
            track_sort_name=Coalesce(
                NullIf(
                    "track_display_name",
                    Value("", output_field=models.TextField()),
                ),
                "track_name",
                Value("", output_field=models.TextField()),
                output_field=models.TextField(),
            ),
        )

    def get_table_kwargs(self):
        kwargs = super().get_table_kwargs()
        kwargs["request"] = self.request
        return kwargs

class FilteredArtistListView(PerPageMixin, ExportMixin, SingleTableMixin, FilterView):
    model = Artist
    table_class = ArtistsTable
    template_name = 'logviewer/artists.html'
    filterset_class = ArtistFilter

    table_pagination = {
        'per_page': 250,
        'paginator_class': LazyPaginator,
    }

    def get_queryset(self):
        qs = super().get_queryset()

        return qs.annotate(
            artist_sort_name=Coalesce(
                NullIf(
                    "artist_display_name",
                    Value("", output_field=models.TextField()),
                ),
                "artist_name",
                Value("", output_field=models.TextField()),
                output_field=models.TextField(),
            )
        ).order_by("artist_sort_name")

    def get_table_kwargs(self):
        kwargs = super().get_table_kwargs()
        kwargs["request"] = self.request
        return kwargs

class FilteredLogListView(PerPageMixin, ExportMixin, SingleTableMixin, FilterView):
    model = Log
    table_class = LogTable
    template_name = 'logviewer/log.html'

    table_pagination = {
        'per_page': 250,
        'paginator_class': LazyPaginator,
    }

    def get_queryset(self):
        return super().get_queryset().select_related(
            "trackid",
            "trackid__artistid",
        ).order_by("-date", "-timestamp")

    def get_table_kwargs(self):
        kwargs = super().get_table_kwargs()
        kwargs["request"] = self.request
        return kwargs

def announcement_file_statuses(track):
    track_id = track.pk
    category = track.categoryid.category if track.categoryid_id else ""
    include_eighties = "80s" in (category or "").casefold()
    settings = UtilitySettings.objects.filter(pk=1).first() or UtilitySettings()
    voice_labels = {
        provider: dict(voices) for provider, voices in SPEECH_VOICES.items()
    }
    voice_labels["microsoft"].update(LEGACY_MICROSOFT_VOICES)
    shifts = (
        ("Morning", settings.track_speech_provider, settings.track_speech_voice),
        ("Afternoon", settings.male_track_speech_provider, settings.male_track_speech_voice),
        ("Night", settings.second_male_track_speech_provider, settings.second_male_track_speech_voice),
        ("80s show", EIGHTIES_SHOW_PROVIDER, EIGHTIES_SHOW_VOICE),
    )
    shift_labels = []
    for name, provider, voice in shifts:
        voice_label = voice_labels.get(provider, {}).get(voice, voice or "Unknown voice")
        voice_label = voice_label.removesuffix(" (female)").removesuffix(" (male)")
        shift_labels.append(f"{name} ({voice_label})")
    records = {
        record.variant: record
        for record in AnnouncementVoice.objects.filter(track_id=track_id)
    }
    labels = (
        "artist + title", "title + artist", "year music", "title from year",
    )
    providers = dict(SPEECH_PROVIDERS)
    directory = announcement_path(track_id, 1).parent
    try:
        if not stat.S_ISDIR(directory.stat().st_mode):
            raise NotADirectoryError(str(directory))
        directory_available = True
    except OSError:
        logging.getLogger(__name__).warning(
            "Announcement directory is unavailable: %s", directory, exc_info=True,
        )
        directory_available = False

    statuses = []
    for num in range(1, 17 if include_eighties else 13):
        label = labels[(num - 1) % 4]
        display = "File status unavailable"
        if directory_available:
            path = announcement_path(track_id, num)
            try:
                exists = stat.S_ISREG(path.stat().st_mode)
            except FileNotFoundError:
                exists = False
            except OSError:
                logging.getLogger(__name__).warning(
                    "Could not check announcement file: %s", path, exc_info=True,
                )
                exists = None
            if exists is False:
                display = "File missing"
            elif exists:
                record = records.get(num)
                if record and record.provider:
                    provider = providers.get(record.provider, record.provider)
                    voice = voice_labels.get(record.provider, {}).get(
                        record.voice, record.voice or "Unknown voice",
                    )
                    display = f"File exists: {provider} / {voice}"
                else:
                    display = "File exists: service and voice unknown"
        statuses.append({
            "number": num, "label": label, "display": display,
            "shift": shift_labels[(num - 1) // 4],
            "variety": (num - 1) % 4 + 1,
            "requires_year": (num - 1) % 4 + 1 in (3, 4),
        })
    return statuses


@require_GET
def track_announcement_status(request, pk):
    track = get_object_or_404(Track, pk=pk)
    return JsonResponse({"announcements": announcement_file_statuses(track)})


def track_and_artist_edit(request, pk):
    track = get_object_or_404(Track, pk=pk)
    artist = track.artistid

    track_changed = "track_display_name" in request.POST
    artist_changed = "artist_display_name" in request.POST
    regenerate1_clicked = "regenerate_audio_1" in request.POST
    regenerate2_clicked = "regenerate_audio_2" in request.POST

    track_saved = False
    artist_saved = False

    if request.method == "POST":
        if regenerate1_clicked or regenerate2_clicked:
            settings, _ = UtilitySettings.objects.get_or_create(pk=1)
            validate_speech_options(
                settings.track_speech_provider, settings.track_speech_voice, gender="female",
            )
            title, spoken_artist = spoken_names(
                track, artist.display_name, settings.track_speech_provider, settings.track_speech_voice,
            )
            if regenerate1_clicked:
                text = spoken_artist + ' with ' + title + ' on J-95!'
                num = 1
            else:
                text = title + ", that's " + spoken_artist + ' on K-V-W-J!'
                num = 2
            regenerate_audio(
                text, track.id, num,
                provider=settings.track_speech_provider, voice=settings.track_speech_voice,
            )
            return redirect(request.path_info)
        if track_changed:
            track_form = TrackDisplayForm(request.POST, instance=track)
            if track_form.is_valid():
                try:
                    track_form.save()
                    track_saved = True
                except IntegrityError:
                    track_form.add_error(None, "Display name already exists.")
        else:
            track_form = TrackDisplayForm(instance=track)

        if artist_changed:
            artist_form = ArtistDisplayForm(request.POST, instance=artist)
            if artist_form.is_valid():
                try:
                    artist_form.save()
                    artist_saved = True
                except IntegrityError:
                    artist_form.add_error(None, "Display name already exists.")
        else:
            artist_form = ArtistDisplayForm(instance=artist)

        if track_saved or artist_saved:
            next_url = request.POST.get("next") or reverse("playback-list")
            return redirect(next_url)
    else:
        track_form = TrackDisplayForm(instance=track)
        artist_form = ArtistDisplayForm(instance=artist)

    return render(
        request,
        "logviewer/track_artist_edit.html",
        {
            "track": track,
            "artist": artist,
            "track_form": track_form,
            "artist_form": artist_form,
            "announcements": announcement_file_statuses(track),
        },
    )

def artist_edit(request, pk):
    artist = get_object_or_404(Artist, pk=pk)

    tracks_list = artist.track_set.select_related("artistid", "categoryid", "yearid")
    tracks_table = TracksTable(tracks_list)

    regenerate_all_clicked = "regenerate_all_audio" in request.POST

    artist_changed = "artist_display_name" in request.POST

    artist_saved = False

    if request.method == "POST":
        if regenerate_all_clicked:
            for track in tracks_list:
                title, spoken_artist = spoken_names(track, artist.display_name, "openai", "nova")
                text = spoken_artist + ' with ' + title + ' on J-95!'
                num = 1
                regenerate_audio(text, track.id, num)
                text = title + ", that's "  + spoken_artist + ' on K-V-W-J!'
                num = 2
                regenerate_audio(text, track.id, num)
            return redirect(request.path_info)
        if artist_changed:
            artist_form = ArtistDisplayForm(request.POST, instance=artist)
            if artist_form.is_valid():
                try:
                    artist_form.save()
                    artist_saved = True
                except IntegrityError:
                    artist_form.add_error(None, "Display name already exists.")
        else:
            artist_form = ArtistDisplayForm(instance=artist)

        if artist_saved:
            next_url = request.POST.get("next") or reverse("playback-list")
            return redirect(next_url)
    else:
        artist_form = ArtistDisplayForm(instance=artist)

    return render(
        request,
        "logviewer/artist_edit.html",
        {
            "artist": artist,
            "artist_form": artist_form,
            "tracks_table": tracks_table,
            "audio_form": ArtistAudioForm(
                include_eighties=tracks_list.filter(categoryid__category__icontains="80s").exists(),
            ),
        },
    )



def index(request):
    latest_month_list = Playback.objects.filter(
        date__startswith='2026-03'
    ).select_related("trackid", "trackid__artistid")

    output = ", ".join(
        [
            p.trackid.artistid.artist_display_name
            or p.trackid.artistid.artist_name
            or ""
            for p in latest_month_list
        ]
    )
    return HttpResponse(output)

def tracks(request):
    tracks_list = Track.objects.all(
    ).select_related("artistid")

    output = ", ".join(
        [
            p.artistid.artist_display_name
            or p.artistid.artist_name
            or ""
            for p in tracks_list
        ]
    )
    return HttpResponse(output)

def artists(request):
    artists_list = Artist.objects.all(
    )

    output = ", ".join(
        [
            p.artistid.artist_display_name
            or p.artistid.artist_name
            or ""
            for p in artists_list
        ]
    )
    return HttpResponse(output)