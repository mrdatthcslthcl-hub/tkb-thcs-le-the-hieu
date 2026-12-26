"""Precompute fast static Zalo Dynamic API replies from the latest school PDF."""

from datetime import date, datetime, timedelta
from html import unescape
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.request import Request, urlopen

from render_tkb import render_class_png, render_teacher_png
from tkb_service import (PAGE_URL, fetch_latest, fetch_pdf_url, parse_pdf, response,
                         teacher_display_name, teacher_response,
                         teacher_schedules, teacher_slug, unresolved_composite_lessons,
                         unresolved_response, words_by_page)


OUTPUT = Path(__file__).with_name("public")
MIRROR_URL = "https://tkb-thcs-le-the-hieu.web.simai.vn/tkb.json"
DRIVE_SOURCE_FOLDER_ID = "1q91aW6Ow7MdQ1PTVEsQsRgSE3K9P1721"
DRIVE_BACKUP_FOLDER_ID = "1vMxNBQ635rnxOiyUjJKW3vADy9QoTMku"
REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "mrdatthcslthcl-hub/tkb-thcs-le-the-hieu")
BRANCH = os.environ.get("GITHUB_REF_NAME", "main")
IMAGE_BASE_URL = os.environ.get(
    "IMAGE_BASE_URL",
    f"https://raw.githubusercontent.com/{REPOSITORY}/{BRANCH}/public",
).rstrip("/")


def load_recent_mirror() -> dict:
    with urlopen(MIRROR_URL, timeout=20) as response:
        snapshot = json.load(response)
    start = datetime.strptime(snapshot["start_date"], "%d/%m/%Y").date()
    if not 0 <= (date.today() - start).days <= 7:
        raise ValueError("External timetable copy is not from this week")
    if len(snapshot["classes"]) < 15 or not snapshot["pdf_url"].startswith("https://thcscamchinhcl.quangtri.edu.vn/"):
        raise ValueError("External timetable copy is incomplete")
    return snapshot


def parse_drive_sections(pdf: bytes, url: str) -> list[dict]:
    """Read each campus pair separately; one pair may span two school weeks."""
    snapshots = []
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / "source.pdf"
        source.write_bytes(pdf)
        subprocess.run(["pdfseparate", str(source), str(Path(folder) / "page-%d.pdf")],
                       check=True, capture_output=True, timeout=30)
        pages = sorted(Path(folder).glob("page-*.pdf"),
                       key=lambda path: int(path.stem.split("-")[-1]))
        if not pages or len(pages) % 2:
            raise ValueError("PDF does not contain campus page pairs")
        for index in range(0, len(pages), 2):
            pair = Path(folder) / f"pair-{index}.pdf"
            subprocess.run(["pdfunite", str(pages[index]), str(pages[index + 1]), str(pair)],
                           check=True, capture_output=True, timeout=30)
            section = pair.read_bytes()
            content = subprocess.check_output(["pdftotext", "-layout", str(pair), "-"],
                                              timeout=20).decode("utf-8", errors="replace")
            heading = re.search(
                r"TUẦN\s+(\d+)(?:\s*\+\s*(\d+))?\s+TỪ\s+NGÀY\s+(\d{1,2}/\d{1,2}/\d{4})",
                content, re.I,
            )
            if not heading:
                raise ValueError(f"Page pair {index // 2 + 1} has no readable heading")
            first_week, second_week = int(heading.group(1)), heading.group(2)
            first_date = datetime.strptime(heading.group(3), "%d/%m/%Y").date()
            if second_week is None:
                title = f"Thời khóa biểu tuần {first_week} - Từ {first_date:%d/%m/%Y}"
                snapshots.append(parse_pdf(section, url, title))
                continue
            second_week = int(second_week)
            if second_week != first_week + 1:
                raise ValueError("Combined weeks are not consecutive")
            day_sequences = [[day for _, day in sorted((y, int(t)) for x, y, t in words
                              if 70 < x < 85 and t in {"2", "3", "4", "5", "6", "7"})]
                             for words in words_by_page(section)]
            if len(day_sequences) != 2 or day_sequences[0] != day_sequences[1]:
                raise ValueError("Campus pages have different weekday sequences")
            days = day_sequences[0]
            split = next((i for i in range(1, len(days)) if days[i] <= days[i - 1]), None)
            if split is None or days[0] != 2 or days[split] != 2:
                raise ValueError("Cannot identify the boundary between combined weeks")
            for week, start, mapping in (
                (first_week, first_date, tuple(day if i < split else None
                                                for i, day in enumerate(days))),
                (second_week, first_date + timedelta(days=7),
                 tuple(day if i >= split else None for i, day in enumerate(days))),
            ):
                title = f"Thời khóa biểu tuần {week} - Từ {start:%d/%m/%Y}"
                snapshots.append(parse_pdf(section, url, title, mapping))
    return snapshots


def load_drive_pdf() -> list[dict]:
    """Choose the newest readable PDF and retain all weeks printed in it."""
    candidates = []
    for priority, folder_id in enumerate((DRIVE_BACKUP_FOLDER_ID, DRIVE_SOURCE_FOLDER_ID)):
        try:
            listing_url = f"https://drive.google.com/embeddedfolderview?id={folder_id}#list"
            with urlopen(listing_url, timeout=20) as response:
                listing = response.read().decode("utf-8", errors="replace")
        except Exception as exc:
            print(f"Drive folder {folder_id} cannot be listed: {exc}")
            continue
        matches = re.findall(
            r'href="https://drive\.google\.com/file/d/([A-Za-z0-9_-]+)/view[^\"]*".*?'
            r'<div class="flip-entry-title">([^<]+)</div>',
            listing, re.DOTALL,
        )
        for file_id, raw_name in matches:
            name = unescape(raw_name)
            if not name.lower().endswith(".pdf"):
                continue
            url = f"https://drive.google.com/uc?export=download&id={file_id}"
            try:
                with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as response:
                    pdf = response.read(10_000_001)
                if len(pdf) > 10_000_000 or not pdf.startswith(b"%PDF-"):
                    raise ValueError("Invalid or oversized PDF")
                snapshots = parse_drive_sections(pdf, url)
                eligible_starts = []
                for snapshot in snapshots:
                    start = datetime.strptime(snapshot["start_date"], "%d/%m/%Y").date()
                    # Keep the current school week through Friday; publish the
                    # next Monday's schedule on Saturday's scheduled run.
                    # A multiweek PDF must not replace the current week early.
                    if -2 <= (date.today() - start).days <= 13:
                        eligible_starts.append(start)
                if eligible_starts:
                    candidates.append((max(eligible_starts), priority, snapshots))
            except Exception as exc:
                print(f"Drive PDF {name} cannot be parsed: {exc}")
    if not candidates:
        raise ValueError("No recent, readable PDF in the shared Drive folder")
    return sorted(max(candidates, key=lambda item: (item[0], item[1]))[2],
                  key=lambda item: datetime.strptime(item["start_date"], "%d/%m/%Y"))


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def timetable_fingerprint(snapshot: dict) -> str:
    """Stable digest of the timetable content, including teacher assignments."""
    content = {
        "week": snapshot["week"],
        "start_date": snapshot["start_date"],
        "classes": snapshot["classes"],
    }
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def unavailable_teacher_response(name: str) -> dict:
    return {"version": "chatbot", "content": {"messages": [{
        "type": "text", "text": f"Chưa xác nhận được lịch dạy của GV {teacher_display_name(name)} trong TKB hiện tại. Vui lòng xem PDF trên trang trường.",
    }]}}


def image_response(title: str, image_url: str) -> dict:
    """Keep a clickable fallback if Zalo cannot preview the image URL."""
    return multi_image_response([(title, image_url)])


def multi_image_response(items: list[tuple[str, str]]) -> dict:
    messages = []
    for title, image_url in items:
        messages.extend([
            {"type": "text", "text": title,
             "buttons": [{"name": "Mở ảnh TKB", "type": "url", "url": image_url},
                         {"name": "Xem TKB chung", "type": "url", "url": PAGE_URL}]},
            {"type": "image", "image_url": image_url, "caption": title},
        ])
    return {"version": "chatbot", "content": {"messages": messages}}


def main() -> None:
    try:
        snapshots = load_drive_pdf()
        eligible = [item for item in snapshots if
                    -2 <= (date.today() - datetime.strptime(item["start_date"], "%d/%m/%Y").date()).days <= 13]
        snapshot = eligible[-1]
        source_mode = "drive_pdf"
    except Exception as exc:
        print(f"Drive PDF unavailable: {exc}; trying the school timetable")
        try:
            pdf, pdf_url, title = fetch_latest()
            snapshot = parse_pdf(pdf, pdf_url, title)
            snapshots = [snapshot]
            source_mode = "school"
        except Exception as school_exc:
            print(f"School timetable unavailable: {school_exc}; trying the published copy")
            mirror = load_recent_mirror()
            try:
                pdf = fetch_pdf_url(mirror["pdf_url"])
                snapshot = parse_pdf(pdf, mirror["pdf_url"], mirror["title"])
                snapshots = [snapshot]
                source_mode = "published_pdf"
            except Exception as pdf_exc:
                print(f"School PDF unavailable: {pdf_exc}; using the published data")
                snapshot = mirror
                snapshots = [snapshot]
                source_mode = "published_copy"
    if any(set(item["classes"]) != set(snapshot["classes"]) for item in snapshots):
        raise ValueError("Weeks in the PDF do not have the same class list")
    teachers = teacher_schedules(snapshot)
    slugs = [teacher_slug(name) for name in teachers]
    if any(not slug for slug in slugs) or len(slugs) != len(set(slugs)):
        raise ValueError("Teacher names produce empty or duplicate URL segments")
    OUTPUT.mkdir(exist_ok=True)
    start = datetime.strptime(snapshot["start_date"], "%d/%m/%Y").date()
    image_folder = f"anh/{start.isoformat()}-tuan-{snapshot['week']}"
    images_dir = OUTPUT / image_folder
    fresh = -7 <= (date.today() - start).days <= 13
    if fresh:
        # A corrected PDF can change teacher slugs within the same week.
        # Remove PNGs for names no longer in the snapshot before Drive sync
        # checks that image counts match the current timetable.
        expected_images = {
            "lop": {f"{code}.png" for code in snapshot["classes"]},
            "gv": {f"{slug}.png" for slug in slugs},
        }
        for group, names in expected_images.items():
            for old_image in (images_dir / group).glob("*.png"):
                if old_image.name not in names:
                    old_image.unlink()
    for code in sorted(snapshot["classes"]):
        if fresh:
            week_images = []
            for item in snapshots:
                week_start = datetime.strptime(item["start_date"], "%d/%m/%Y").date()
                relative = f"anh/{week_start.isoformat()}-tuan-{item['week']}/lop/{code}.png"
                render_class_png(item, code, OUTPUT / relative)
                week_images.append((
                    f"TKB lớp {code} — tuần {item['week']}, từ {item['start_date']}",
                    f"{IMAGE_BASE_URL}/{relative}",
                ))
            write_json(OUTPUT / f"{code}.json", multi_image_response(week_images))
        else:
            write_json(OUTPUT / f"{code}.json", response(snapshot, code))
        for day in range(2, 8):
            write_json(OUTPUT / f"{code}-thu{day}.json", response(snapshot, code, str(day)))
    teacher_dir = OUTPUT / "gv"
    teacher_dir.mkdir(exist_ok=True)
    index_path = teacher_dir / "index.json"
    old_index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {}
    old_names = [item["name"] for item in old_index.get("teachers", [])]
    same_source = (old_index.get("source") == snapshot["pdf_url"]
                   and old_index.get("starts") == snapshot["start_date"])
    if teachers:
        for name in sorted(set(old_names) | set(teachers)):
            slug = teacher_slug(name)
            if name in teachers and fresh:
                relative = f"{image_folder}/gv/{slug}.png"
                render_teacher_png(snapshot, name, teacher_display_name(name),
                                   teachers[name], OUTPUT / relative)
                write_json(teacher_dir / f"{slug}.json", image_response(
                    f"Lịch dạy GV {teacher_display_name(name)} — tuần {snapshot['week']}, từ {snapshot['start_date']}",
                    f"{IMAGE_BASE_URL}/{relative}",
                ))
            else:
                write_json(teacher_dir / f"{slug}.json",
                           teacher_response(snapshot, name) if name in teachers else unavailable_teacher_response(name))
            for day in range(2, 8):
                write_json(teacher_dir / f"{slug}-thu{day}.json",
                           teacher_response(snapshot, name, str(day)) if name in teachers else unavailable_teacher_response(name))
        write_json(index_path, {
            "week": snapshot["week"], "starts": snapshot["start_date"], "source": snapshot["pdf_url"],
            "unresolved_composite_path": "gv/chua-xac-nhan.json",
            "unresolved_count": len(unresolved_composite_lessons(snapshot)),
            "teachers": [{"name": name, "full_name": teacher_display_name(name),
                          "path": f"gv/{teacher_slug(name)}.json"}
                         for name in sorted(teachers)],
        })
        write_json(teacher_dir / "chua-xac-nhan.json", unresolved_response(snapshot))
        teacher_count = len(teachers)
        unresolved_count = len(unresolved_composite_lessons(snapshot))
    elif same_source:
        # The published snapshot predates teacher indexing, but is the same PDF.
        teacher_count = len(old_names)
        unresolved_count = old_index.get("unresolved_count", 0)
        print("Teacher data retained from the same PDF")
    else:
        # Preserve class lookup while withholding teacher schedules from another week.
        for name in old_names:
            slug = teacher_slug(name)
            for suffix in ["", *(f"-thu{day}" for day in range(2, 8))]:
                write_json(teacher_dir / f"{slug}{suffix}.json", unavailable_teacher_response(name))
        write_json(index_path, {"week": snapshot["week"], "starts": snapshot["start_date"],
                                "source": snapshot["pdf_url"], "teachers": []})
        write_json(teacher_dir / "chua-xac-nhan.json", unavailable_teacher_response("các tiết ghép"))
        teacher_count = 0
        unresolved_count = 0
        print("::warning::No teacher data in source snapshot; class responses remain available")
    # This changes once a week even during holidays, keeping the scheduled
    # workflow active while avoiding a Render deploy every day.
    year, week, _ = date.today().isocalendar()
    # This represents the published timetable itself, not the PDF URL or the
    # time of the scheduled check. A replaced PDF at the same URL is detected.
    write_json(OUTPUT / "status.json", {
        "week": snapshot["week"],
        "starts": snapshot["start_date"],
        "display_weeks": [{"week": item["week"], "starts": item["start_date"]}
                          for item in snapshots],
        "timetable_fingerprint": timetable_fingerprint(snapshot),
        "source": snapshot["pdf_url"],
        "update_source": source_mode,
        "checked_iso_week": f"{year}-{week:02d}",
        "classes": sorted(snapshot["classes"]),
        "teacher_count": teacher_count,
        "unresolved_composite_count": unresolved_count,
        "image_base_url": IMAGE_BASE_URL,
    })
    print(f"Prepared {len(snapshot['classes'])} classes for timetable week {snapshot['week']}")


if __name__ == "__main__":
    main()
