"""Fixed RF-DETR 1.12.1 Nano Core ML contract. No RF-DETR import at runtime."""
import hashlib
from importlib.metadata import version
import json
from pathlib import Path
import platform
import stat

EXPORT_VERSION = '1.12.1'
PACKAGE = 'nano.mlpackage'
COMPILED = 'nano.mlmodelc'
SIDE = '.rfdetr.json'
SHAPE = (1, 3, 384, 384)
MEANS = (.485, .456, .406)
STDS = (.229, .224, .225)
CLASSES = 91  # includes unused COCO IDs and the final no-object logit
TOPK = 300
DTYPES = {65552: 'float16', 65568: 'float32'}


def digest(path, *, upstream=False):
    """Hash regular files only; upstream mode matches 1.12.1 _runtime/metadata.py."""
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError('Invalid model directory')
    h = hashlib.sha256()
    count = 0
    for member in sorted(path.rglob('*')):
        info = member.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('Model bundles must contain only regular files and directories')
        name = member.relative_to(path).as_posix().encode()
        if not upstream:
            h.update(len(name).to_bytes(4, 'big'))
            h.update(info.st_size.to_bytes(8, 'big'))
        h.update(name)
        with member.open('rb') as stream:
            while chunk := stream.read(1024 * 1024):
                h.update(chunk)
        count += 1
    if not count:
        raise ValueError('Empty model bundle')
    return h.hexdigest()


def read_json(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError('Invalid model metadata file')
    return json.loads(path.read_bytes())


def contract(package):
    payload = read_json(package.with_name(package.name + SIDE))
    source = digest(package, upstream=True)
    if payload['artifact_sha256'] != source:
        raise ValueError('RF-DETR sidecar does not match the package')
    meta = payload['metadata']
    expected = dict(schema_version=1, producer_version=EXPORT_VERSION, format='coreml', task='detect',
                    variant='rfdetr-nano', input_shape=list(SHAPE), input_layout='NCHW', input_name=0,
                    outputs={'pred_boxes': 0, 'pred_logits': 1}, means=list(MEANS), stds=list(STDS),
                    pixel_scale=1 / 255, channel_order='RGB', resize_interpolation='bilinear',
                    resize_antialias=False, box_format='cxcywh_normalized', selection_policy='all_logits',
                    num_classes=CLASSES - 1, num_select=TOPK)
    if (any(meta.get(k) != v for k, v in expected.items()) or meta['input_dtype'] not in DTYPES.values()
            or meta['class_id_to_name'].get('1') != 'person'):
        raise ValueError('Unsupported RF-DETR Nano export contract')
    return source, meta['input_dtype']


def cache_path(root, source):
    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        raise RuntimeError('Core ML requires native Apple-silicon macOS')
    if int(platform.mac_ver()[0].split('.')[0]) < 14:
        raise RuntimeError('Core ML requires macOS 14 or later')
    # compile_model calls the OS Core ML compiler, not Xcode. Darwin's version includes the OS build.
    identity = f'1:{source}:{platform.machine()}:{platform.version()}:{version("coremltools")}'
    return root / ('compiled-' + hashlib.sha256(identity.encode()).hexdigest())


def cached(cache, input_dtype):
    if not stat.S_ISDIR(cache.lstat().st_mode):
        raise ValueError('Invalid compiled cache directory')
    info = read_json(cache / 'interface.json')
    names = info['names']
    if (not isinstance(names, list) or len(names) != 3 or any(not isinstance(n, str) or not n for n in names)
            or names[1] == names[2] or info['input_dtype'] != input_dtype
            or info['sha256'] != digest(cache / COMPILED)):
        raise ValueError('Invalid compiled model cache')
    return names


def open_compiled(path):
    import coremltools as ct

    policy = ct.ComputeUnit.CPU_AND_NE
    model = ct.models.CompiledMLModel(str(path), compute_units=policy)
    if model.compute_unit != policy:
        raise RuntimeError('Core ML did not retain CPU_AND_NE')
    return model


def prepare_rgb(np, torch, pixels, divisor, mean, std):
    # 1.12.1 _prediction/core.py: float32 / 255 -> tensor bilinear (no antialias,
    # align_corners=False) -> subtract mean, divide std. No PIL resize or fused math.
    batch = torch.empty((1, 3, *pixels.shape[:2]), dtype=torch.float32, device='cpu')
    np.copyto(batch[0].numpy(), pixels.transpose(2, 0, 1))
    batch.div_(divisor)
    if tuple(batch.shape) != SHAPE:
        batch = torch.nn.functional.interpolate(batch, size=SHAPE[2:], mode='bilinear',
                                                align_corners=False, antialias=False)
    return batch.sub_(mean).div_(std)


def person_rows(np, boxes, probabilities, width, height, threshold, topk=TOPK):
    # 1.12.1 models/postprocess.py: sigmoid(float32), strict threshold, stable
    # descending score across ALL query/class pairs, ties by ascending flat index.
    # With finite tensors, scores at/below threshold cannot occupy a kept slot.
    if (probabilities.ndim != 3 or boxes.shape != (*probabilities.shape[:2], 4)
            or probabilities.shape[0] != 1 or probabilities.shape[-1] != CLASSES
            or boxes.dtype.kind != 'f'):
        raise ValueError('Unexpected Core ML output tensors')
    scores = probabilities.ravel()
    if not np.isfinite(scores).all():
        raise ValueError('Nonfinite Core ML scores')
    indices = np.flatnonzero(scores > np.float32(threshold))
    order = indices[np.argsort(-scores[indices], kind='stable')[:topk]]
    people = order[order % CLASSES == 1]
    if not people.size:
        return (), ()
    # Upstream box_ops + PostProcess scaling, but only on selected person rows.
    center_x, center_y, w, h = boxes[0, people // CLASSES].astype(np.float32, copy=False).T
    xyxy = np.stack((center_x - .5 * w, center_y - .5 * h, center_x + .5 * w, center_y + .5 * h), axis=1)
    if not np.isfinite(xyxy).all():
        raise ValueError('Nonfinite Core ML person box')
    scale = np.array((width, height, width, height), dtype=np.float32)
    xyxy *= scale
    np.clip(xyxy, 0, scale, out=xyxy)
    return xyxy, scores[people]


def prepared_contract(root):
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ValueError('Invalid prepared model directory')
    source, dtype = contract(root / PACKAGE)
    if source != read_json(root / 'source.json')['sha256']:
        raise ValueError('Prepared model does not match its source')
    return source, dtype


class NanoANE:
    backend = 'coreml-cpu-and-ne'

    @classmethod
    def load(cls, root, confidence):
        source, dtype = prepared_contract(root)
        cache = cache_path(root, source)
        names = cached(cache, dtype)
        return cls(open_compiled(cache / COMPILED), names, dtype, confidence)

    def __init__(self, session, names, dtype, confidence):
        import numpy as np
        import torch

        self.np, self.torch = np, torch
        self.session = session
        self.input, self.boxes, self.logits = names
        self.dtype = dtype
        self.confidence = confidence
        self.divisor = torch.tensor(255, dtype=torch.float32, device='cpu')
        self.mean = torch.tensor(MEANS, dtype=torch.float32, device='cpu').reshape(1, 3, 1, 1)
        self.std = torch.tensor(STDS, dtype=torch.float32, device='cpu').reshape(1, 3, 1, 1)

    def rows(self, pixels):
        h, w, _ = pixels.shape
        batch = prepare_rgb(self.np, self.torch, pixels, self.divisor, self.mean, self.std)
        # Match _runtime/adapters.py: cast the fixed NCHW input; borrow native output arrays.
        value = batch.to(dtype=getattr(self.torch, self.dtype)).contiguous().numpy()
        prediction = self.session.predict({self.input: value})
        logits = self.torch.from_numpy(prediction[self.logits])
        if not logits.is_floating_point():
            raise ValueError('Unexpected Core ML logits type')
        probabilities = logits.float().sigmoid().numpy()
        return person_rows(self.np, prediction[self.boxes], probabilities, w, h, self.confidence)
