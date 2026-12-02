"""One still image that shows how a GIF moves: up to six frames in time order, tiled."""
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat

MAX_CELLS = 6
MAX_SIDE = 1024
MAX_FRAMES_READ = 400
MAX_PIXELS_READ = 80_000_000  # width x height x frames decoded per GIF
SAME_FRAME = 2.5  # mean grey-level difference below which two picks count as one
HEADER = 24
LABEL_MIN = (96, 64)
_LAYOUT = {1: (1, 1), 2: (2, 1), 3: (3, 1), 4: (2, 2), 5: (3, 2), 6: (3, 2)}


def _frames(image):
    """[(start_ms, RGB frame)] of a multi-frame image, bounded in count and pixels."""
    count = min(getattr(image, 'n_frames', 1), MAX_FRAMES_READ,
                max(1, MAX_PIXELS_READ // max(1, image.width * image.height)))
    frames, at = [], 0
    for index in range(count):
        image.seek(index)
        rgba = image.convert('RGBA')
        flat = Image.new('RGB', rgba.size, 'white')
        flat.paste(rgba, mask=rgba.getchannel('A'))
        frames.append((at, flat))
        duration = image.info.get('duration') or 100
        at += min(max(int(duration), 20), 10_000)
    return frames, at


def _signature(frame):
    # Colour, not grey: red and green frames have almost the same brightness.
    return frame.resize((48, 48))


def _picks(frames):
    """Frames at evenly spaced moments, dropping ones that look like the previous pick."""
    last_start = frames[-1][0]
    moments = [last_start * k / (MAX_CELLS - 1) for k in range(MAX_CELLS)] if last_start else [0]
    chosen, previous = [], None
    for moment in moments:
        index = max(i for i, (start, _) in enumerate(frames) if start <= moment)
        if chosen and index == chosen[-1]:
            continue
        signature = _signature(frames[index][1])
        if previous is not None and max(ImageStat.Stat(ImageChops.difference(previous, signature)).mean) < SAME_FRAME:
            continue
        chosen.append(index)
        previous = signature
    return chosen


def _font(size):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow before 10.1
        return ImageFont.load_default()


def storyboard(image):
    """(RGB sheet, info) for an animated image, or None for a still one.

    info: frames (decoded), seconds (one loop), cells (frames shown).
    """
    if getattr(image, 'n_frames', 1) <= 1:
        return None
    frames, total = _frames(image)
    picks = _picks(frames)
    cols, rows = _LAYOUT[len(picks)]
    width, height = frames[0][1].size
    scale = min(MAX_SIDE / (cols * width), (MAX_SIDE - HEADER) / (rows * height), 1.0)
    cell_w, cell_h = max(1, int(width * scale)), max(1, int(height * scale))
    sheet = Image.new('RGB', (cols * cell_w, HEADER + rows * cell_h), 'white')
    draw = ImageDraw.Draw(sheet)
    title = (f'GIF {total / 1000:.1f}s loop, {len(picks)} frames in time order' if len(picks) > 1
             else f'GIF {total / 1000:.1f}s, nearly still')
    draw.text((6, 4), title, fill='black', font=_font(15))
    label_font = _font(13)
    for cell, index in enumerate(picks):
        start, frame = frames[index]
        x, y = (cell % cols) * cell_w, HEADER + (cell // cols) * cell_h
        sheet.paste(frame.resize((cell_w, cell_h), Image.Resampling.LANCZOS), (x, y))
        if len(picks) > 1 and cell_w >= LABEL_MIN[0] and cell_h >= LABEL_MIN[1]:  # never cover a tiny cell
            label = f'{cell + 1} {start / 1000:.1f}s'
            box = draw.textbbox((x + 4, y + 3), label, font=label_font)
            draw.rectangle((box[0] - 3, box[1] - 2, box[2] + 3, box[3] + 2), fill='black')
            draw.text((x + 4, y + 3), label, fill='white', font=label_font)
    return sheet, {'frames': len(frames), 'seconds': round(total / 1000, 1), 'cells': len(picks)}


def caption(info):
    """The model-facing line that comes before the sheet."""
    if info['cells'] == 1:
        return f"以下GIF动图（{info['seconds']}秒）画面基本静止，只给一帧。"
    return (f"以下GIF动图（共{info['frames']}帧，一轮{info['seconds']}秒）按时间顺序拼成{info['cells']}格分镜，"
            "从左到右、从上到下播放，格子左上角是序号和时刻。")
