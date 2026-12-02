#!/usr/bin/env python3
"""Prepare a trusted fixed-shape Nano bundle offline; never start Sentry."""
import argparse
from dataclasses import replace
from functools import partial
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import shutil
import tempfile
from time import perf_counter

from ane_detector import (COMPILED, DTYPES, EXPORT_VERSION, PACKAGE, SHAPE, SIDE, NanoANE,
                          cache_path, cached, contract, digest, open_compiled, prepared_contract)
from person_detector import WEIGHTS_SHA256, format_boxes, offline_environment


def load_checkpoint(weights):
    if version('rfdetr') != EXPORT_VERSION:
        raise ValueError(f'Use RF-DETR {EXPORT_VERSION} in the export environment')
    if weights.is_symlink() or not weights.is_file():
        raise ValueError('Use the original local Nano checkpoint')
    offline_environment()
    with weights.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != WEIGHTS_SHA256:
            raise ValueError('Nano weights do not match the pinned upstream checkpoint')
        import torch
        from rfdetr import RFDETRNano

        stream.seek(0)
        # Only the pinned official checkpoint may use the legacy pickle reader.
        state = torch.load(stream, map_location='cpu', weights_only=False)['model']
    # Nano at patch size 16 uses the bundled DINOv2 config, not hub weights.
    model = RFDETRNano(device='cpu', pretrain_weights=None)
    # Nano detection checkpoints precede the auxiliary keypoint mask. Keep its default.
    state.setdefault('_kp_active_mask', model.model.model.state_dict()['_kp_active_mask'])
    model.model.model.load_state_dict(state, strict=True)
    return model


def export(model, target):
    from rfdetr.export._coreml.exporter import CoreMLConfig, CoreMLExporter
    from rfdetr.export._runtime.metadata import metadata_from_model
    from rfdetr.export.prepare import prepare_export_graph

    class PackageOnly(CoreMLExporter):
        def _import_coreml_api(self):
            api = super()._import_coreml_api()
            return replace(api, convert=partial(api.convert, skip_model_load=True))

    exporter = PackageOnly(CoreMLConfig(output_dir=target, output_name=Path(PACKAGE).stem,
                                        variant_name=model.size, compute_precision='float16', neural_engine=True))
    exporter.check_dependencies()
    meta = metadata_from_model(model, format='coreml', shape=SHAPE[2:], batch_size=1, dynamic_batch=False)
    # The process owns the model and is done with eager prediction; no deepcopy or device round-trip.
    graph = prepare_export_graph(model.model.model, model.model_config, shape=SHAPE[2:], device='cpu',
                                 batch_size=1, metadata=meta)
    return exporter(graph)


def sample_images(paths):
    from PIL import Image

    images = [Image.new('RGB', (960, 540))]
    for path in paths:
        with Image.open(path) as image:
            images.append(image.convert('RGB'))
    return images


def native_rows(model, image):
    result = model.predict(image, threshold=.45, include_source_image=False)
    people = result.class_id == 1
    return format_boxes(result.xyxy[people], result.confidence[people], *image.size)


def compare(expected, observed, *, pixels, confidence):
    remaining = list(observed)
    if len(expected) != len(remaining):
        raise ValueError(f'Nano round trip changed the person count: {len(expected)} to {len(remaining)}')
    # FP16 can reorder near-tied people without changing boxes or the alert.
    for a in expected:
        for i, b in enumerate(remaining):
            if (max(abs(x-y) for x,y in zip(a['xyxy'], b['xyxy'])) <= pixels
                    and abs(a['confidence']-b['confidence']) <= confidence):
                del remaining[i]
                break
        else:
            raise ValueError('Nano round trip changed a person box or confidence beyond tolerance')


def interface(ct, package, dtype):
    spec = ct.models.utils.load_spec(str(package))
    inputs, outputs = spec.description.input, spec.description.output
    if spec.WhichOneof('Type') != 'mlProgram' or len(inputs) != 1 or len(outputs) != 2:
        raise ValueError('Unexpected Core ML model interface')
    feature = inputs[0].type
    array = feature.multiArrayType
    if (feature.WhichOneof('Type') != 'multiArrayType' or tuple(array.shape) != SHAPE
            or array.WhichOneof('ShapeFlexibility') is not None or DTYPES.get(array.dataType) != dtype):
        raise ValueError('Unexpected Core ML input shape or type')
    return [inputs[0].name, outputs[0].name, outputs[1].name]


def compile_cache(root, source, dtype, images, expected=None):
    target = cache_path(root, source)
    if target.exists() or target.is_symlink():
        cached(target, dtype)
        print('compile=reused', flush=True)
        return
    import coremltools as ct
    import numpy as np

    package = root / PACKAGE
    names = interface(ct, package, dtype)
    with tempfile.TemporaryDirectory(dir=root) as temp:
        stage = Path(temp)
        compiled = stage / COMPILED
        start = perf_counter()
        ct.models.utils.compile_model(str(package), destination_path=str(compiled))
        print(f'compile_seconds={perf_counter() - start:.3f}', flush=True)
        # Specialization is tied to the model URL; load only at its permanent path.
        stage.rename(target)
    try:
        start = perf_counter()
        compiled = target / COMPILED
        lane = NanoANE(open_compiled(compiled), names, dtype, .45)
        for i, image in enumerate(images):
            actual = format_boxes(*lane.rows(np.asarray(image)), *image.size)
            if expected is not None:
                # FP16/rewrite tolerance for smoke acceptance, not an accuracy benchmark.
                compare(expected[i], actual, pixels=max(2, max(image.size) * .01), confidence=.03)
        print(f'compiled_load_and_smoke_seconds={perf_counter() - start:.3f}', flush=True)
        marker = target / 'interface.tmp'
        with marker.open('x') as entry:
            json.dump(dict(names=names, input_dtype=dtype, sha256=digest(compiled)), entry)
        # The cache is unavailable until this complete interface file exists.
        marker.replace(target / 'interface.json')
    except BaseException:
        shutil.rmtree(target)
        raise


def prepare(root, weights=None, package=None, sha256=None, images=()):
    cache_path(root, '')  # Refuse unsupported hosts/missing tooling before touching the target.
    if root.exists() or root.is_symlink():
        source, dtype = prepared_contract(root)
        if sha256 and sha256 != source:
            raise ValueError('Existing prepared model does not match the trusted digest')
        print('export=reused', flush=True)
        target = cache_path(root, source)
        compile_cache(root, source, dtype, () if target.exists() else sample_images(images))
        return
    if weights is None and package is None:
        raise ValueError('First prepare requires --weights or --package and --sha256')
    with tempfile.TemporaryDirectory(dir=root.parent) as temp:
        stage = Path(temp)
        start = perf_counter()
        samples = sample_images(images)
        expected = None
        if package is not None:
            source, _ = contract(package)
            if source != sha256:
                raise ValueError('Imported package does not match the trusted digest')
            shutil.copytree(package, stage / PACKAGE)
            shutil.copyfile(package.with_name(package.name + SIDE), stage / (PACKAGE + SIDE))
            print('export=imported', flush=True)
        else:
            model = load_checkpoint(weights)
            expected = [native_rows(model, image) for image in samples]
            print(f'checkpoint_and_reference_seconds={perf_counter() - start:.3f}', flush=True)
            start = perf_counter()
            export(model, stage)
            del model
            print(f'export_seconds={perf_counter() - start:.3f}', flush=True)
        source, dtype = contract(stage / PACKAGE)
        if package is not None and source != sha256:
            raise ValueError('Imported package changed during preparation')
        (stage / 'source.json').write_text(json.dumps(dict(sha256=source)))
        stage.rename(root)
    try:
        compile_cache(root, source, dtype, samples, expected)
    except BaseException:
        shutil.rmtree(root)
        raise
    print(f'package_sha256={source}', flush=True)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, help='New model directory, or an existing Sentry model directory to reuse')
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument('--weights', type=Path, help='Original pinned Nano checkpoint')
    inputs.add_argument('--package', type=Path, help='Trusted RF-DETR 1.12.1 Nano FP16 ANE mlpackage and adjacent sidecar')
    parser.add_argument('--sha256', help='Trusted RF-DETR artifact_sha256 for --package')
    parser.add_argument('--image', action='append', default=[], type=Path, help='Local image for round-trip smoke test')
    args = parser.parse_args()
    if args.package and not args.sha256 or args.sha256 and not args.package:
        parser.error('--package and --sha256 must be supplied together')
    offline_environment()
    prepare(args.directory.absolute(), args.weights, args.package, args.sha256, args.image)


if __name__ == '__main__':
    main()
