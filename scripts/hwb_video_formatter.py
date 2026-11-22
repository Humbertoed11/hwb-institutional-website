#!/usr/bin/env python3
"""HWB Cleaning Services LLC — Universal Video & Thumbnail Formatter.

Applies the approved HWB brand template (Deep Navy #0F172A + White + Safety
Gold #FACC15, InterDisplay-ExtraBold, zero distortion) to any raw jobsite clip:
  - Vertical (9:16) Shorts / LinkedIn / Reels -> 1080x1920 + Split-Card Thumb
  - Horizontal (16:9) Long-Form YouTube       -> 1920x1080 + Top-Bar Thumb
  - Automatic GPS/metadata stripping (-map_metadata -1) & -14 LUFS loudness
  - Optional direct upload to YouTube (@hwbcleaning) via youtube_token.json
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

REPO_ROOT = Path(__file__).resolve().parent.parent
VAULT_ROOT = (
    REPO_ROOT / "HWB-COMPANY" / "HWB-SALES-MARKETING" / "HWB-MEDIA-VAULT"
)
READY_DIR = VAULT_ROOT / "02_YOUTUBE_READY"
LOGO_PATH = (
    REPO_ROOT
    / "HWB-COMPANY"
    / "HWB-IT"
    / "HWB-IT-WEBSITE"
    / "static"
    / "logo_standard_transparent.png"
)
TOKEN_PATH = (
    REPO_ROOT
    / "HWB-COMPANY"
    / "HWB-IT"
    / "HWB-IT-WEBSITE"
    / "scripts"
    / "youtube_token.json"
)
FONT_BOLD = "/usr/share/fonts/opentype/inter/InterDisplay-ExtraBold.otf"
FONT_SEMI = "/usr/share/fonts/opentype/inter/InterDisplay-SemiBold.otf"

NAVY_HEX = "0x0f172a"
GOLD_HEX = "0xfacc15"
BLUE_HEX = "0x38bdf8"

NAVY_RGBA = (15, 23, 42, 255)
NAVY_GLASS = (15, 23, 42, 212)
GOLD_RGBA = (250, 204, 21, 255)
BLUE_RGBA = (56, 189, 248, 255)
WHITE_RGBA = (255, 255, 255, 255)

FACILITY_URLS: Dict[str, str] = {
    "warehouse": "https://www.hwbcleaning.com/facilities/warehouses-industrial",
    "construction": (
        "https://www.hwbcleaning.com/facilities/construction-subdivisions"
    ),
    "daycare": "https://www.hwbcleaning.com/facilities/daycare-childcare",
    "school": "https://www.hwbcleaning.com/facilities/schools-education",
    "medical": "https://www.hwbcleaning.com/facilities/medical-dental",
    "office": "https://www.hwbcleaning.com/facilities/corporate-offices",
    "general": "https://www.hwbcleaning.com/get-quote",
}


def probe_video(video_path: Path) -> Tuple[int, int, float]:
    """Return display (width, height, duration_sec) accounting for rotation."""
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    data = json.loads(subprocess.check_output(cmd, text=True))
    dur = float(data["format"]["duration"])
    vstream = next(
        s for s in data["streams"] if s.get("codec_type") == "video"
    )
    w, h = int(vstream["width"]), int(vstream["height"])
    rot = 0
    for sd in vstream.get("side_data_list", []):
        if "rotation" in sd:
            rot = abs(int(sd["rotation"]))
    if rot in (90, 270):
        w, h = h, w
    return w, h, dur


def _escape_drawtext(text: str) -> str:
    """Escape special characters for ffmpeg drawtext filter."""
    return (
        text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )


def build_video(
    src: Path,
    out_mp4: Path,
    mode: str,
    line1: str,
    line2: str,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
    voiceover: Optional[Path] = None,
    framing: str = "crop",
    cta_line1: str = "HWB CLEANING SERVICES  |  TEXAS",
    cta_line2: str = "HWBCLEANING.COM  •  (214) 586-0257",
) -> float:
    """Render branded HWB MP4 (GPS stripped, -14 LUFS, zero distortion)."""
    _, _, raw_dur = probe_video(src)
    clip_end = min(end_sec, raw_dur) if end_sec else raw_dur
    dur = max(1.0, clip_end - start_sec)

    t1 = _escape_drawtext(line1.upper())
    t2 = _escape_drawtext(line2.upper())
    c1 = _escape_drawtext(cta_line1.upper())
    c2 = _escape_drawtext(cta_line2.upper())

    if mode == "short" and framing == "stack":
        w, h = 1080, 1920
        box_y, box_h = 200, 174
        l1_y, l2_y = 228, 294
        cta_y = 1410
        v_chain = (
            f"[0:v]trim=start={start_sec}:end={clip_end},"
            f"setpts=PTS-STARTPTS,fps=30,split=2[vbg][vfg];"
            f"[vbg]scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},gblur=sigma=28,"
            f"eq=brightness=-0.18:saturation=0.85[bg];"
            f"[vfg]scale={w}:-2:flags=lanczos,"
            f"unsharp=5:5:0.45:5:5:0.0,eq=contrast=1.06:saturation=1.08,"
            f"pad={w}:ih+8:0:4:color={GOLD_HEX}[fg];"
            f"[bg][fg]overlay=0:(H-h)/2,"
            f"drawbox=x=70:y={box_y}:w=940:h={box_h}:color={NAVY_HEX}@0.84:"
            f"t=fill,"
            f"drawtext=fontfile='{FONT_BOLD}':text='{t1}':fontcolor=white:"
            f"fontsize=42:x=(w-text_w)/2:y={l1_y},"
            f"drawtext=fontfile='{FONT_BOLD}':text='{t2}':"
            f"fontcolor={GOLD_HEX}:fontsize=46:x=(w-text_w)/2:y={l2_y},"
            f"drawbox=x=90:y={cta_y}:w=900:h=130:color={NAVY_HEX}@0.86:"
            f"t=fill,"
            f"drawtext=fontfile='{FONT_BOLD}':text='{c1}':fontcolor=white:"
            f"fontsize=35:x=(w-text_w)/2:y={cta_y + 24},"
            f"drawtext=fontfile='{FONT_SEMI}':text='{c2}':"
            f"fontcolor={BLUE_HEX}:fontsize=33:x=(w-text_w)/2:y={cta_y + 74}"
            f"[vout];"
        )
    elif mode == "short":
        w, h = 1080, 1920
        box_y, box_h = 220, 168
        l1_y, l2_y = 248, 308
        cta_y = 1390
        cta_start = max(0.0, dur - 5.5)
        vf = (
            f"trim=start={start_sec}:end={clip_end},setpts=PTS-STARTPTS,"
            f"scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},fps=30,eq=contrast=1.06:saturation=1.08,"
            f"drawbox=x=80:y={box_y}:w=920:h={box_h}:color={NAVY_HEX}@0.78:"
            f"t=fill,"
            f"drawtext=fontfile='{FONT_BOLD}':text='{t1}':fontcolor=white:"
            f"fontsize=46:x=(w-text_w)/2:y={l1_y},"
            f"drawtext=fontfile='{FONT_BOLD}':text='{t2}':fontcolor={GOLD_HEX}:"
            f"fontsize=50:x=(w-text_w)/2:y={l2_y},"
            f"drawbox=x=110:y={cta_y}:w=860:h=126:color={NAVY_HEX}@0.82:"
            f"t=fill:enable='gte(t,{cta_start:.2f})',"
            f"drawtext=fontfile='{FONT_BOLD}':"
            f"text='{c1}':fontcolor=white:"
            f"fontsize=36:x=(w-text_w)/2:y={cta_y + 22}:"
            f"enable='gte(t,{cta_start:.2f})',"
            f"drawtext=fontfile='{FONT_SEMI}':"
            f"text='{c2}':fontcolor={BLUE_HEX}:"
            f"fontsize=34:x=(w-text_w)/2:y={cta_y + 72}:"
            f"enable='gte(t,{cta_start:.2f})'"
        )
        v_chain = f"[0:v]{vf}[vout];"
    else:
        w, h = 1920, 1080
        cta_start = max(0.0, dur - 8.0)
        vf = (
            f"trim=start={start_sec}:end={clip_end},setpts=PTS-STARTPTS,"
            f"scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},fps=30,eq=contrast=1.05:saturation=1.06,"
            f"drawbox=x=360:y=56:w=1200:h=142:color={NAVY_HEX}@0.80:"
            f"t=fill:enable='between(t,0.3,6.5)',"
            f"drawtext=fontfile='{FONT_BOLD}':text='{t1}':fontcolor=white:"
            f"fontsize=46:x=(w-text_w)/2:y=78:enable='between(t,0.3,6.5)',"
            f"drawtext=fontfile='{FONT_BOLD}':text='{t2}':fontcolor={GOLD_HEX}:"
            f"fontsize=48:x=(w-text_w)/2:y=134:enable='between(t,0.3,6.5)',"
            f"drawbox=x=460:y=918:w=1000:h=112:color={NAVY_HEX}@0.84:"
            f"t=fill:enable='gte(t,{cta_start:.2f})',"
            f"drawtext=fontfile='{FONT_BOLD}':"
            f"text='{c1}':fontcolor=white:"
            f"fontsize=34:x=(w-text_w)/2:y=936:enable='gte(t,{cta_start:.2f})',"
            f"drawtext=fontfile='{FONT_SEMI}':"
            f"text='{c2}':fontcolor={BLUE_HEX}:"
            f"fontsize=32:x=(w-text_w)/2:y=980:enable='gte(t,{cta_start:.2f})'"
        )
        v_chain = f"[0:v]{vf}[vout];"

    fade_out_st = max(0.2, dur - 0.4)
    cmd = ["ffmpeg", "-y", "-i", str(src)]
    if voiceover:
        cmd.extend(["-i", str(voiceover)])
        fc = (
            f"{v_chain}"
            f"[0:a]atrim=start={start_sec}:end={clip_end},asetpts=PTS-STARTPTS,"
            f"volume=0.22[bg];"
            f"[1:a]loudnorm=I=-14:TP=-1.5:LRA=11[vo];"
            f"[bg][vo]amix=inputs=2:duration=first:dropout_transition=2,"
            f"afade=t=in:st=0:d=0.15,afade=t=out:st={fade_out_st:.2f}:d=0.4"
            f"[aout]"
        )
    else:
        fc = (
            f"{v_chain}"
            f"[0:a]atrim=start={start_sec}:end={clip_end},asetpts=PTS-STARTPTS,"
            f"loudnorm=I=-14:TP=-1.5:LRA=11,afade=t=in:st=0:d=0.15,"
            f"afade=t=out:st={fade_out_st:.2f}:d=0.4[aout]"
        )

    cmd.extend(
        [
            "-filter_complex",
            fc,
            "-map",
            "[vout]",
            "-map",
            "[aout]",
            "-map_metadata",
            "-1",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ]
    )
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)
    return dur


def _fit_cover(img: Image.Image, tw: int, th: int) -> Image.Image:
    """Scale and center-crop without distortion to fill (tw, th)."""
    sw, sh = img.size
    scale = max(tw / sw, th / sh)
    nw, nh = int(round(sw * scale)), int(round(sh * scale))
    resized = img.resize((nw, nh), Image.Resampling.LANCZOS)
    left = (nw - tw) // 2
    top = (nh - th) // 2
    return resized.crop((left, top, left + tw, top + th))


def _fit_font(
    draw: ImageDraw.ImageDraw, text: str, font_path: str, max_px: int, start_sz: int
) -> ImageFont.FreeTypeFont:
    """Shrink font size until text fits cleanly inside max_px."""
    sz = start_sz
    while sz > 28:
        f = ImageFont.truetype(font_path, sz)
        bb = draw.textbbox((0, 0), text, font=f)
        if (bb[2] - bb[0]) <= max_px:
            return f
        sz -= 2
    return ImageFont.truetype(font_path, 28)


def build_thumbnail(
    src: Path,
    out_jpg: Path,
    mode: str,
    line1: str,
    line2: str,
    frame_sec: float,
    framing: str = "crop",
    cta_line1: str = "HWB CLEANING SERVICES  |  TEXAS",
    cta_line2: str = "HWBCLEANING.COM  •  (214) 586-0257",
) -> None:
    """Generate crisp 9:16 Short cover or 16:9 HD thumbnail from raw video."""
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp_frame = tmp.name
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-ss",
                f"{frame_sec:.2f}",
                "-i",
                str(src),
                "-frames:v",
                "1",
                tmp_frame,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        raw_im = Image.open(tmp_frame).convert("RGB")
    finally:
        if os.path.exists(tmp_frame):
            os.remove(tmp_frame)

    raw_im = ImageEnhance.Contrast(raw_im).enhance(1.08)
    raw_im = ImageEnhance.Color(raw_im).enhance(1.08)
    logo = Image.open(LOGO_PATH).convert("RGBA")

    f_l1 = ImageFont.truetype(FONT_BOLD, 64 if mode == "short" else 62)
    f_l2 = ImageFont.truetype(FONT_BOLD, 68 if mode == "short" else 66)
    f_foot = ImageFont.truetype(FONT_SEMI, 26)

    if mode == "short":
        # True 1080x1920 (9:16) Vertical YouTube Shorts Cover (zero stretch!)
        if framing == "stack":
            bg = _fit_cover(raw_im, 1080, 1920).filter(
                ImageFilter.GaussianBlur(radius=28)
            )
            bg = ImageEnhance.Brightness(bg).enhance(0.62)
            canvas = bg.convert("RGBA")
            fg_h = int(round(raw_im.height * (1080 / raw_im.width)))
            fg = raw_im.resize((1080, fg_h), Image.Resampling.LANCZOS)
            fg_y = (1920 - fg_h) // 2
            od_fg = ImageDraw.Draw(canvas)
            od_fg.rectangle([0, fg_y - 4, 1080, fg_y + fg_h + 4], fill=GOLD_RGBA)
            canvas.paste(fg.convert("RGBA"), (0, fg_y))
            box_y, cta_y = 200, 1410
        else:
            canvas = _fit_cover(raw_im, 1080, 1920).convert("RGBA")
            box_y, cta_y = 220, 1390

        ov = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
        od = ImageDraw.Draw(ov)
        od.rectangle([70, box_y, 1010, box_y + 174], fill=NAVY_GLASS)
        od.rectangle([90, cta_y, 990, cta_y + 130], fill=NAVY_GLASS)
        canvas = Image.alpha_composite(canvas, ov)
        draw = ImageDraw.Draw(canvas)

        f_s1 = _fit_font(draw, line1.upper(), FONT_BOLD, 880, 48)
        f_s2 = _fit_font(draw, line2.upper(), FONT_BOLD, 880, 52)
        b1 = draw.textbbox((0, 0), line1.upper(), font=f_s1)
        b2 = draw.textbbox((0, 0), line2.upper(), font=f_s2)
        draw.text(
            ((1080 - (b1[2] - b1[0])) // 2, box_y + 28),
            line1.upper(),
            font=f_s1,
            fill=WHITE_RGBA,
        )
        draw.text(
            ((1080 - (b2[2] - b2[0])) // 2, box_y + 92),
            line2.upper(),
            font=f_s2,
            fill=GOLD_RGBA,
        )

        bt = cta_line1.upper()
        bs = cta_line2.upper()
        f_cb = _fit_font(draw, bt, FONT_BOLD, 840, 36)
        f_cs = _fit_font(draw, bs, FONT_SEMI, 840, 34)
        bb1 = draw.textbbox((0, 0), bt, font=f_cb)
        bb2 = draw.textbbox((0, 0), bs, font=f_cs)
        draw.text(
            ((1080 - (bb1[2] - bb1[0])) // 2, cta_y + 24),
            bt,
            font=f_cb,
            fill=WHITE_RGBA,
        )
        draw.text(
            ((1080 - (bb2[2] - bb2[0])) // 2, cta_y + 74),
            bs,
            font=f_cs,
            fill=BLUE_RGBA,
        )
    else:
        # Option 1 Widescreen: Full-bleed HD frame + clean centered top Deep Navy/Gold bar
        canvas = _fit_cover(raw_im, 1280, 720).convert("RGBA")
        ov = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
        od = ImageDraw.Draw(ov)
        od.rectangle([100, 42, 1180, 218], fill=NAVY_GLASS)
        od.rectangle([720, 616, 1244, 688], fill=NAVY_GLASS)
        canvas = Image.alpha_composite(canvas, ov)
        draw = ImageDraw.Draw(canvas)

        b1 = draw.textbbox((0, 0), line1.upper(), font=f_l1)
        b2 = draw.textbbox((0, 0), line2.upper(), font=f_l2)
        draw.text(
            ((1280 - (b1[2] - b1[0])) // 2, 58),
            line1.upper(),
            font=f_l1,
            fill=WHITE_RGBA,
        )
        draw.text(
            ((1280 - (b2[2] - b2[0])) // 2, 130),
            line2.upper(),
            font=f_l2,
            fill=GOLD_RGBA,
        )

        ct = "HWBCLEANING.COM  •  (214) 586-0257"
        cb = draw.textbbox((0, 0), ct, font=f_foot)
        draw.text(
            (720 + (524 - (cb[2] - cb[0])) // 2, 638),
            ct,
            font=f_foot,
            fill=BLUE_RGBA,
        )

        lh = 52
        lw = int(logo.width * (lh / logo.height))
        logo_sm = logo.resize((lw, lh), Image.Resampling.LANCZOS)
        draw.rounded_rectangle(
            [36, 616, 36 + lw + 26, 616 + lh + 20], radius=10, fill=WHITE_RGBA
        )
        canvas.paste(logo_sm, (49, 626), logo_sm)

    canvas.convert("RGB").save(out_jpg, "JPEG", quality=93, optimize=True)


def write_upload_copy(
    out_txt: Path,
    title: str,
    facility: str,
    campaign_slug: str,
    mode: str,
) -> None:
    """Write ready-to-paste YouTube title, UTM description, and pinned comment."""
    url = FACILITY_URLS.get(facility, FACILITY_URLS["general"])
    medium = "short" if mode == "short" else "video"
    utm = f"{url}?utm_source=youtube&utm_medium={medium}&utm_campaign={campaign_slug}"
    body = (
        f"TITLE:\n{title}\n\n"
        f"DESCRIPTION:\n"
        f"Real Texas commercial cleaning crews and equipment in action from "
        f"HWB Cleaning Services LLC.\n\n"
        f"Book a 15-minute facility walkthrough: {utm}\n"
        f"Office: (214) 586-0257 | Email: sales@hwbcleaning.com\n\n"
        f"#commercialcleaning #janitorial #texasbusiness #dfwbusiness"
        f"{' #shorts' if mode == 'short' else ''}\n\n"
        f"PINNED COMMENT:\n"
        f"Need dependable commercial cleaning in Dallas-Fort Worth or across "
        f"Texas? Schedule a quick walkthrough: {utm} | (214) 586-0257\n"
    )
    out_txt.write_text(body, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Format raw HWB jobsite video + Option-1 HD thumbnail."
    )
    parser.add_argument("input_video", type=Path, help="Path to raw video file")
    parser.add_argument("--slug", required=True, help="Output base filename slug")
    parser.add_argument("--line1", required=True, help="Top white caption line")
    parser.add_argument("--line2", required=True, help="Second gold caption line")
    parser.add_argument("--title", required=True, help="YouTube video title")
    parser.add_argument(
        "--mode",
        choices=["auto", "short", "long"],
        default="auto",
        help="Output aspect mode (default: auto-detect from source)",
    )
    parser.add_argument(
        "--facility",
        choices=list(FACILITY_URLS.keys()),
        default="warehouse",
        help="Target hwbcleaning.com UTM landing page",
    )
    parser.add_argument("--start", type=float, default=0.0, help="Trim start (sec)")
    parser.add_argument("--end", type=float, default=None, help="Trim end (sec)")
    parser.add_argument(
        "--framing",
        choices=["crop", "stack"],
        default="crop",
        help="Short framing: crop (vertical raw) or stack (16:9 blur-stack)",
    )
    parser.add_argument(
        "--cta-line1",
        default="HWB CLEANING SERVICES  |  TEXAS",
        help="Bottom CTA card top line",
    )
    parser.add_argument(
        "--cta-line2",
        default="HWBCLEANING.COM  •  (214) 586-0257",
        help="Bottom CTA card second line",
    )
    parser.add_argument(
        "--thumb-sec", type=float, default=None, help="Frame time for HD thumbnail"
    )
    parser.add_argument("--voiceover", type=Path, default=None, help="Optional VO file")
    args = parser.parse_args()

    w, h, raw_dur = probe_video(args.input_video)
    mode = args.mode
    if mode == "auto":
        mode = "short" if h >= w else "long"

    READY_DIR.mkdir(parents=True, exist_ok=True)
    out_mp4 = READY_DIR / f"{args.slug}_{mode}.mp4"
    out_jpg = (
        READY_DIR / f"{args.slug}_cover_9x16.jpg"
        if mode == "short"
        else READY_DIR / f"{args.slug}_thumb_1280x720.jpg"
    )
    out_txt = READY_DIR / f"{args.slug}_Upload-Copy.txt"

    dur = build_video(
        src=args.input_video,
        out_mp4=out_mp4,
        mode=mode,
        line1=args.line1,
        line2=args.line2,
        start_sec=args.start,
        end_sec=args.end,
        voiceover=args.voiceover,
        framing=args.framing,
        cta_line1=args.cta_line1,
        cta_line2=args.cta_line2,
    )
    thumb_t = (
        args.thumb_sec
        if args.thumb_sec is not None
        else min(raw_dur - 0.5, args.start + dur * 0.5)
    )
    build_thumbnail(
        src=args.input_video,
        out_jpg=out_jpg,
        mode=mode,
        line1=args.line1,
        line2=args.line2,
        frame_sec=max(0.0, thumb_t),
        framing=args.framing,
        cta_line1=args.cta_line1,
        cta_line2=args.cta_line2,
    )
    write_upload_copy(
        out_txt=out_txt,
        title=args.title,
        facility=args.facility,
        campaign_slug=args.slug,
        mode=mode,
    )
    print(f"OK [{mode.upper()} {dur:.1f}s] -> {out_mp4}")
    print(f"THUMB -> {out_jpg}")
    print(f"COPY  -> {out_txt}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
