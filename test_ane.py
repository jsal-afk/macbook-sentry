"""Offline tests: temporary bundles and fixed tensors, no camera or model downloads."""
import hashlib
import importlib.util
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import ane_detector as ane
import macbook_sentry as cli
import person_detector as person
import prepare_ane as prep


def fake_package(root):
    package = root / ane.PACKAGE
    package.mkdir()
    (package / 'weights').write_bytes(b'weights')
    source = hashlib.sha256(b'weightsweights').hexdigest()
    meta = dict(schema_version=1, producer_version='1.12.1', format='coreml', task='detect', variant='rfdetr-nano',
                input_shape=[1, 3, 384, 384], input_layout='NCHW', input_dtype='float32', input_name=0,
                outputs={'pred_boxes': 0, 'pred_logits': 1}, means=[.485, .456, .406], stds=[.229, .224, .225],
                pixel_scale=1 / 255, channel_order='RGB', resize_interpolation='bilinear', resize_antialias=False,
                box_format='cxcywh_normalized', selection_policy='all_logits', num_classes=90, num_select=300,
                class_id_to_name={'1': 'person'})
    sidecar = root / (ane.PACKAGE + ane.SIDE)
    sidecar.write_text(json.dumps(dict(artifact_sha256=source, metadata=meta)))
    return package, source


class Prepared(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.package, self.source = fake_package(self.root)

    def test_bad_sidecar_and_package_are_rejected(self):
        self.assertEqual(ane.contract(self.package), (self.source, 'float32'))
        side = self.root / (ane.PACKAGE + ane.SIDE)
        payload = json.loads(side.read_text())
        payload['metadata']['outputs']['pred_logits'] = 0
        side.write_text(json.dumps(payload))
        with self.assertRaisesRegex(ValueError, 'contract'):
            ane.contract(self.package)
        (self.package / 'weights').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'sidecar'):
            ane.contract(self.package)

    def test_symlink_inside_bundle_rejected(self):
        (self.package / 'extra').symlink_to(self.package / 'weights')
        with self.assertRaises(ValueError):
            ane.contract(self.package)

    def test_host_cache_key_changes_with_source_os_or_tooling(self):
        platform = NS(system=lambda: 'Darwin', machine=lambda: 'arm64', mac_ver=lambda: ('14.6',), version=Mock())
        with patch.object(ane, 'platform', platform), patch.object(ane, 'version', return_value='9.0') as version:
            platform.version.return_value = 'build A'
            first = ane.cache_path(self.root, self.source)
            self.assertNotEqual(first, ane.cache_path(self.root, 'new-source'))
            platform.version.return_value = 'build B'
            self.assertNotEqual(first, ane.cache_path(self.root, self.source))
            platform.version.return_value = 'build A'
            version.return_value = '9.1'
            self.assertNotEqual(first, ane.cache_path(self.root, self.source))
            platform.machine = lambda: 'x86_64'
            with self.assertRaisesRegex(RuntimeError, 'Apple-silicon'):
                ane.cache_path(self.root, self.source)

    def test_spec_refuses_dynamic_or_mismatched_input(self):
        array = NS(shape=ane.SHAPE, dataType=65568, WhichOneof=Mock(return_value=None))
        feature = NS(multiArrayType=array, WhichOneof=lambda _: 'multiArrayType')
        spec = NS(description=NS(input=[NS(name='pixels', type=feature)],
                                 output=[NS(name='b'), NS(name='l')]), WhichOneof=lambda _: 'mlProgram')
        ct = NS(models=NS(utils=NS(load_spec=lambda _: spec)))
        self.assertEqual(prep.interface(ct, self.package, 'float32'), ['pixels', 'b', 'l'])
        with self.assertRaisesRegex(ValueError, 'shape or type'):
            prep.interface(ct, self.package, 'float16')
        array.WhichOneof.return_value = 'shapeRange'
        with self.assertRaisesRegex(ValueError, 'shape or type'):
            prep.interface(ct, self.package, 'float32')

    def test_prepare_reuses_native_compilation_and_detects_damage(self):
        def compile_model(model, *, destination_path):
            self.assertEqual(Path(model).name, ane.PACKAGE)
            path = Path(destination_path)
            path.mkdir()
            (path / 'network').write_bytes(b'compiled')

        compiler = Mock(side_effect=compile_model)
        ct = NS(models=NS(utils=NS(compile_model=compiler)))
        root = self.root / 'prepared'
        cache = root / 'cache'
        with (patch.dict(sys.modules, {'coremltools': ct, 'numpy': NS()}),
              patch.object(prep, 'cache_path', side_effect=lambda directory, _: directory / 'cache'),
              patch.object(ane, 'cache_path', return_value=cache),
              patch.object(prep, 'load_checkpoint') as checkpoint,
              patch.object(prep, 'sample_images', return_value=[]),
              patch.object(prep, 'interface', return_value=['input', 'boxes', 'logits']),
              patch.object(prep, 'open_compiled') as open_model,
              patch.object(prep, 'NanoANE'), redirect_stdout(io.StringIO())):
            with self.assertRaisesRegex(ValueError, 'trusted digest'):
                prep.prepare(root, package=self.package, sha256='wrong')
            self.assertFalse(root.exists())
            compiler.side_effect = RuntimeError('native compile failed')
            with self.assertRaisesRegex(RuntimeError, 'native compile failed'):
                prep.prepare(root, package=self.package, sha256=self.source)
            self.assertFalse(root.exists())
            compiler.reset_mock()
            compiler.side_effect = compile_model
            prep.prepare(root, package=self.package, sha256=self.source)
            prep.prepare(root)
            compiler.assert_called_once()
            open_model.assert_called_once_with(cache / ane.COMPILED)
            checkpoint.assert_not_called()
            (cache / ane.COMPILED / 'network').write_bytes(b'corrupt')
            with self.assertRaisesRegex(ValueError, 'compiled model cache'):
                ane.NanoANE.load(root, .45)

    def test_round_trip_ignores_order_but_not_changed_detections(self):
        left = dict(xyxy=[1, 1, 8, 8], confidence=.8)
        right = dict(xyxy=[20, 1, 28, 8], confidence=.85)
        prep.compare([left, right], [right, left], pixels=1, confidence=.02)
        with self.assertRaisesRegex(ValueError, 'person count'):
            prep.compare([left, right], [left], pixels=1, confidence=.02)
        with self.assertRaisesRegex(ValueError, 'beyond tolerance'):
            prep.compare([left, right], [left, right | dict(confidence=.6)], pixels=1, confidence=.02)

    def test_native_policy_explicit_and_refuses_substitution(self):
        model = NS(compute_unit='CPU_AND_NE')
        factory = Mock(return_value=model)
        ct = NS(ComputeUnit=NS(CPU_AND_NE='CPU_AND_NE'), models=NS(CompiledMLModel=factory))
        with patch.dict(sys.modules, {'coremltools': ct}):
            path = self.root / ane.COMPILED
            self.assertIs(ane.open_compiled(path), model)
            factory.assert_called_once_with(str(path), compute_units='CPU_AND_NE')
            model.compute_unit = 'ALL'
            with self.assertRaisesRegex(RuntimeError, 'CPU_AND_NE'):
                ane.open_compiled(path)


class Selection(unittest.TestCase):
    def test_auto_and_overrides(self):
        config = dict(ffmpeg='/ffmpeg', person_weights='/weights', person_ane='/prepared')
        torch = NS(backends=NS(mps=NS(is_available=lambda: True)))
        with (patch.dict(sys.modules, {'numpy': NS(), 'PIL': NS(Image=NS()), 'torch': torch}),
              patch.object(person, 'offline_environment'), patch.object(person, 'native_model') as native,
              patch.object(ane.NanoANE, 'load', return_value=NS(backend='coreml-cpu-and-ne')) as load):
            self.assertEqual(person.PersonModel(config).backend, 'coreml-cpu-and-ne')
            native.assert_not_called()
            load.assert_called_once()
            for backend in ('cpu', 'mps'):
                self.assertEqual(person.PersonModel(config | {'person_backend': backend}).backend, backend)
                native.assert_called_with(Path('/weights'), backend)
            load.assert_called_once()
            torch.backends.mps.is_available = lambda: False
            self.assertEqual(person.PersonModel(config | {'person_backend': 'mps'}).fallback, 'MPS unavailable')
            for error in (FileNotFoundError, ValueError, ImportError, RuntimeError):
                load.side_effect = error
                selected = person.PersonModel(config)
                self.assertEqual((selected.backend, selected.fallback), ('cpu', f'Core ML unavailable ({error.__name__})'))
            load.reset_mock()
            self.assertEqual(person.PersonModel(dict(ffmpeg='/ffmpeg', person_weights='/weights')).backend, 'cpu')
            load.assert_not_called()

    def test_detection_off_does_not_check_model_or_bot(self):
        with (tempfile.TemporaryDirectory() as temp, patch.object(cli.archive, 'open_archive') as archive,
              patch('sentry.check_space'), patch.object(cli.os, 'access', return_value=True),
              patch.object(cli.telegram_bot, 'validate_binding') as bot, patch.object(person, 'verify_weights') as weights):
            cli.preflight(Path(temp), dict(detection=False, ffmpeg='/ffmpeg', ffprobe='/ffprobe',
                                          microphone_capture='/mic', person_ane='/missing'))
            archive.assert_called_once()
            bot.assert_not_called()
            weights.assert_not_called()


@unittest.skipUnless(importlib.util.find_spec('numpy'), 'requires NumPy for numeric fixtures')
class Postprocess(unittest.TestCase):
    def test_global_rank_threshold_ties_and_pixels(self):
        import numpy as np

        scores = np.zeros((1, 4, 91), dtype=np.float32)
        boxes = np.array([[[.25, .25, .5, .5], [.75, .75, .5, .5], [.5, .5, 1, 1], [.5, .5, .5, .5]]],
                         dtype=np.float16)
        scores[0, :, 1] = [.75, .75, np.float32(.45), np.nextafter(np.float32(.45), np.float32(1))]
        scores[0, 0, 90] = .95  # No-object still consumes a slot in the global top-k.
        scores[0, 0, 3] = .80
        scores[0, 0, 0] = .75  # Lower flat index wins equal probability.
        for limit, expected in ((3, []), (4, [[0, 0, 80, 40]]),
                                (5, [[0, 0, 80, 40], [80, 40, 159, 79]]),
                                (300, [[0, 0, 80, 40], [80, 40, 159, 79], [40, 20, 120, 60]])):
            rows = person.format_boxes(*ane.person_rows(np, boxes, scores, 160, 80, .45, limit), 160, 80)
            self.assertEqual([p['xyxy'] for p in rows], expected)
            gate = person.PersonGate()
            self.assertEqual([gate.update(t, bool(rows)) for t in (0, .5, 1)], [False, bool(expected), False])
        scores[0, 0, 0] = float('nan')
        with self.assertRaises(ValueError):
            ane.person_rows(np, boxes, scores, 160, 80, .45)

    @unittest.skipUnless(importlib.util.find_spec('torch') and importlib.util.find_spec('rfdetr'),
                         'requires the upstream export environment')
    def test_fixed_native_output_against_upstream_torch(self):
        import numpy as np
        import torch
        from rfdetr.models.postprocess import PostProcess
        from torchvision.transforms import functional as transforms

        rng = np.random.default_rng(1)
        boxes = rng.random((1, 300, 4)).astype(np.float16)
        logits = rng.normal(size=(1, 300, 91)).astype(np.float16)
        logits[0, :10, 1] = 4
        logits[0, 10, 1] = np.float16(-.2007)
        predict = Mock(return_value={'boxes': boxes, 'logits': logits})
        lane = ane.NanoANE(NS(predict=predict), ['input', 'boxes', 'logits'], 'float32', .45)
        pixels = rng.integers(0, 256, (540, 960, 3), dtype=np.uint8)
        xyxy, conf = lane.rows(pixels[:, :, ::-1])
        chw = torch.from_numpy(pixels[:, :, ::-1].copy()).permute(2, 0, 1).contiguous().float()
        resized = transforms.resize(chw.div_(torch.tensor(255.0)), [384, 384], antialias=False)
        normalized = transforms.normalize(resized, ane.MEANS, ane.STDS)
        np.testing.assert_array_equal(predict.call_args.args[0]['input'], normalized[None].numpy())
        rows = PostProcess(num_select=300)(dict(pred_boxes=torch.from_numpy(boxes).float(),
                                               pred_logits=torch.from_numpy(logits).float()),
                                          torch.tensor([[540, 960]]), score_threshold=.45)[0]
        people = rows['labels'] == 1
        np.testing.assert_array_equal(xyxy, rows['boxes'][people].numpy())
        np.testing.assert_array_equal(conf, rows['scores'][people].numpy())


if __name__ == '__main__':
    unittest.main()
