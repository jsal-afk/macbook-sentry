#!/usr/bin/env python3
"""Compare Nano lanes with local still images only; one process per timing lane."""
import argparse
import json
import math
from pathlib import Path
import platform
import resource
import statistics
from time import perf_counter, sleep

from ane_detector import PACKAGE, SHAPE
from person_detector import PersonGate, PersonModel, format_boxes, offline_environment
from prepare_ane import compare, load_checkpoint


def run(args):
    from PIL import Image

    # Decode once. Include the app's RGB ingestion in timed calls, not image I/O.
    frames = []
    for path in args.images:
        with Image.open(path) as image:
            rgb = image.convert('RGB')
            frames.append((rgb.tobytes(), *rgb.size))
    start = perf_counter()
    if args.lane == 'upstream':
        from importlib.metadata import version
        from rfdetr import RFDETRInference
        from ane_detector import EXPORT_VERSION

        if version('rfdetr') != EXPORT_VERSION:
            raise ValueError(f'Use RF-DETR {EXPORT_VERSION} for the upstream baseline')
        upstream = RFDETRInference(args.directory / PACKAGE, device='cpu_and_ne')

        def detect(data, width, height):
            result = upstream.predict(Image.frombytes('RGB', (width, height), data), threshold=.45)
            people = result.class_id == 1
            return format_boxes(result.xyxy[people], result.confidence[people], width, height)
    else:
        if args.lane != 'compiled' and args.weights is None:
            raise ValueError('MPS and CPU need --weights')
        selected = 'auto' if args.lane == 'compiled' else args.lane
        model = PersonModel(dict(person_backend=selected, person_ane=str(args.directory), ffmpeg=None,
                                 person_weights=str(args.weights.absolute()) if args.weights else '/'))
        expected = {'compiled': 'coreml-cpu-and-ne', 'mps': 'mps', 'cpu': 'cpu'}[args.lane]
        if model.backend != expected or model.fallback:
            raise RuntimeError(model.fallback or 'Requested backend unavailable')
        detect = model.detect_rgb
    init = perf_counter() - start
    gate = PersonGate()
    latency, rows, alerts = [], [], []
    deadline = perf_counter()
    for i in range(max(args.frames, 2 * len(frames))):
        sleep(max(0, deadline - perf_counter()))
        start = perf_counter()
        # Each image is fed twice so a positive can trigger the original two-hit gate.
        boxes = detect(*frames[(i // 2) % len(frames)])
        latency.append((perf_counter() - start) * 1000)
        rows.append(boxes)
        alerts.append(gate.update(i / 2, bool(boxes)))
        deadline += .5
    warm = sorted(latency[1:])
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return dict(lane=args.lane, init_seconds=init, first_ms=latency[0], median_ms=statistics.median(warm),
                p95_ms=warm[math.ceil(.95 * len(warm)) - 1], over_500ms=sum(t > 500 for t in latency),
                peak_rss_mib=rss / (2**20 if platform.system() == 'Darwin' else 1024), rows=rows, alerts=alerts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    bench = commands.add_parser('run')
    bench.add_argument('lane', choices=('upstream', 'compiled', 'mps', 'cpu'))
    bench.add_argument('directory', type=Path)
    bench.add_argument('report', type=Path)
    bench.add_argument('images', nargs='+', type=Path)
    bench.add_argument('--weights', type=Path)
    bench.add_argument('--frames', type=int, default=41)
    diff = commands.add_parser('compare')
    diff.add_argument('reference', type=Path)
    diff.add_argument('candidate', type=Path)
    diff.add_argument('--pixels', type=float, default=0)
    diff.add_argument('--confidence', type=float, default=1e-6)
    stock = commands.add_parser('export-stock')
    stock.add_argument('weights', type=Path)
    stock.add_argument('directory', type=Path)
    args = parser.parse_args()
    offline_environment()
    if args.command == 'run':
        result = run(args)
        with args.report.open('x') as stream:
            json.dump(result, stream, indent=2)
        print(json.dumps({k: v for k, v in result.items() if k not in ('rows', 'alerts')}))
    elif args.command == 'compare':
        baseline, candidate = (json.loads(p.read_text()) for p in (args.reference, args.candidate))
        if baseline['alerts'] != candidate['alerts'] or len(baseline['rows']) != len(candidate['rows']):
            raise SystemExit('Frame count or alert decisions differ')
        for a, b in zip(baseline['rows'], candidate['rows']):
            compare(a, b, pixels=args.pixels, confidence=args.confidence)
        print(f"Matched person detections and alerts; alerts={sum(candidate['alerts'])}")
    else:
        args.directory.mkdir()  # Never overwrite an earlier baseline.
        model = load_checkpoint(args.weights)
        start = perf_counter()
        model.export(output_dir=str(args.directory), format='coreml', shape=SHAPE[2:], batch_size=1,
                     coreml_precision='float16', coreml_neural_engine=True)
        print(f'stock_export_seconds={perf_counter() - start:.3f}')


if __name__ == '__main__':
    main()
