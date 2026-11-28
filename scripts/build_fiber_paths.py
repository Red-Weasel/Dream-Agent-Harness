#!/usr/bin/env python3
"""Trace the supplied fiber artwork into continuous inward image-ridge paths.

Development-only regeneration: Pillow, NumPy and SciPy; no models or GPU. The
browser consumes the baked result and performs no image search during animation.
Run from the repository root with its existing development environment.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from scipy.ndimage import gaussian_filter
from scipy.signal import find_peaks

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_IMAGE = ROOT / 'dream/gui/static/dream-fibers.png'
DEFAULT_OUTPUT = ROOT / 'dream/gui/static/chat-fiber-paths.js'
STEP = 2
MIN_SPAN = 180


def trace(image_path):
    image = np.array(Image.open(image_path).convert('RGB'), dtype=float)
    height, width = image.shape[:2]
    # Violet light above the near-black background. Small ridges correspond to
    # individual sharp fibers; broad ridges retain defocused source strands.
    signal = np.maximum(0, image[:, :, 2] - .65 * np.maximum(image[:, :, 0], image[:, :, 1]) - 10)
    smoothed = gaussian_filter(signal, .65)
    xx = gaussian_filter(signal, 1.4, order=(0, 2))
    yy = gaussian_filter(signal, 1.4, order=(2, 0))
    xy = gaussian_filter(signal, 1.4, order=(1, 1))
    tangent = .5 * np.arctan2(2 * xy, xx - yy)
    slopes = np.clip(np.tan(tangent), -2.5, 2.5)
    peaks = {x: find_peaks(smoothed[:, x], height=7, prominence=1, distance=2)[0]
             for x in range(0, width, STEP)}

    def follow(seed_x, seed_y, direction):
        points = []
        y = seed_y
        slope = float(slopes[round(y), seed_x])
        for x in range(seed_x + direction * STEP, width if direction > 0 else -1, direction * STEP):
            if seed_x < width / 2 and x > width / 2 - 14 or seed_x >= width / 2 and x < width / 2 + 14:
                break
            predicted = y + slope * direction * STEP
            nearby = [float(candidate) for candidate in peaks[x] if abs(candidate - predicted) < 3]
            if not nearby:
                break

            def cost(candidate):
                local_slope = float(slopes[round(candidate), x])
                step_slope = (candidate - y) / (direction * STEP)
                return (abs(candidate - predicted) * 1.5 + abs(step_slope - slope) * 1.4
                        + abs(local_slope - step_slope) * .65 - float(smoothed[round(candidate), x]) * .015)

            chosen = min(nearby, key=cost)
            row = round(chosen)
            if 1 <= row < height - 1:
                before, center, after = smoothed[row - 1:row + 2, x]
                denominator = before - 2 * center + after
                if denominator < -.1:
                    chosen += float(np.clip(.5 * (before - after) / denominator, -.5, .5))
            step_slope = (chosen - y) / (direction * STEP)
            if abs(step_slope - slope) > 1 or abs(step_slope) > 2.5:
                break
            slope = .68 * step_slope + .32 * slope
            y = chosen
            strength = float(signal[round(y), x])
            if strength < 7:
                break
            points.append([x, round(y, 2), round(min(1, strength / 70), 3)])
        return points

    seeds = []
    for x in range(8, width - 8, 96):
        for top in range(20, height - 20, 70):
            candidates = peaks[x][(peaks[x] >= top) & (peaks[x] < top + 70)]
            for y in sorted(candidates, key=lambda row: smoothed[row, x], reverse=True)[:12]:
                seeds.append((float(smoothed[y, x]), x, int(y)))
    occupied = np.zeros((height, width), dtype=np.uint8)
    paths = []
    for _, x, y in sorted(seeds, reverse=True):
        if occupied[y, x]:
            continue
        points = (list(reversed(follow(x, float(y), -1)))
                  + [[x, float(y), round(min(1, float(signal[y, x]) / 70), 3)]]
                  + follow(x, float(y), 1))
        if len(points) < 65 or points[-1][0] - points[0][0] < MIN_SPAN:
            continue
        overlap = np.mean([occupied[round(point[1]), point[0]] > 0 for point in points])
        if overlap > .45:
            continue
        if x >= width / 2:
            points.reverse()
        group = ('left' if x < width / 2 else 'right') + (
            '-upper' if np.median([point[1] for point in points]) < height / 2 else '-lower')
        paths.append({'id': len(paths), 'group': group, 'points': points})
        for px, py, _ in points:
            row = round(py)
            occupied[max(0, row - 2):min(height, row + 3), px] = 1
        if len(paths) >= 160:
            break
    groups = Counter(path['group'] for path in paths)
    if set(groups) != {'left-upper', 'left-lower', 'right-upper', 'right-lower'} or min(groups.values()) < 8:
        raise ValueError('Source does not provide enough supported paths in each fiber bank; review instead of inventing paths.')
    return {'version': 1, 'width': width, 'height': height,
            'imageSha256': hashlib.sha256(Path(image_path).read_bytes()).hexdigest(), 'paths': paths}


def write(data, destination):
    text = ('/* Generated by scripts/build_fiber_paths.py from the supplied artwork. */\n'
            'window.DreamFiberPaths=Object.freeze(' + json.dumps(data, separators=(',', ':')) + ');\n')
    Path(destination).write_text(text, encoding='utf-8')


def overlay(data, image_path, destination):
    """Developer alignment diagnostic only; never replaces or edits the source art."""
    image = Image.open(image_path).convert('RGB')
    draw = ImageDraw.Draw(image)
    colors = {'left-upper': '#55ff99', 'right-upper': '#ffff44',
              'left-lower': '#44ddff', 'right-lower': '#ff7799'}
    for path in data['paths']:
        draw.line([(point[0], point[1]) for point in path['points']], fill=colors[path['group']], width=1)
    image.save(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', type=Path, default=DEFAULT_IMAGE)
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--overlay', type=Path)
    args = parser.parse_args()
    data = trace(args.image)
    write(data, args.output)
    if args.overlay:
        overlay(data, args.image, args.overlay)
    print(json.dumps({'paths': len(data['paths']), 'groups': dict(Counter(p['group'] for p in data['paths'])),
                      'width': data['width'], 'height': data['height'], 'bytes': args.output.stat().st_size}))


if __name__ == '__main__':
    main()
