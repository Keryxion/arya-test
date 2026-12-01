"""Wake-word wire validation, authenticated models, and simulated detector selection."""
import asyncio
import hashlib
import json
import re
import struct
from pathlib import Path
from tempfile import NamedTemporaryFile

from urllib.parse import urljoin, urlsplit

import aiohttp


def validate_wake_word(word, wake_word_format=None):
    assert isinstance(word, dict), 'wake_word must be an object'
    assert isinstance(word.get('phrase'), str) and word['phrase'].strip(), 'missing wake phrase'
    models = word.get('models')
    assert isinstance(models, dict), 'wake models must be an object'
    assert set(models) <= {'micro_wake_word', 'open_wake_word'}, 'unknown wake engine'
    if wake_word_format is not None:
        assert set(models) <= {wake_word_format}, 'wake model offered in a format the device does not run'
    for model in models.values():
        assert isinstance(model, dict), 'wake model must be an object'
        assert isinstance(model.get('url'), str) and model['url'], 'missing model URL'
        assert isinstance(model.get('sha256'), str) and re.fullmatch('[0-9a-f]{64}', model['sha256']), 'invalid model sha256'


def model_url(server, reference):
    # Never forward the API key to another host, even for a malformed advertisement.
    server = server.replace('wss://', 'https://', 1).replace('ws://', 'http://', 1)
    url = urljoin(server, reference)
    origin, target = urlsplit(server), urlsplit(url)
    assert (origin.scheme, origin.netloc) == (target.scheme, target.netloc), 'model URL leaves server origin'
    assert not target.username and not target.password, 'model URL contains credentials'
    return url


async def verify_models(http, server, key, word):
    validate_wake_word(word)
    sizes = {}
    for engine, model in word['models'].items():
        url = model_url(server, model['url'])
        # Both absent and incorrect credentials must be rejected before serving bytes.
        for headers in ({}, {'Authorization': 'Bearer arya-test-invalid-key'}):
            async with http.get(url, headers=headers, allow_redirects=False) as response:
                assert response.status == 401, 'wake model endpoint did not require authentication'
        async with http.get(url, headers={'Authorization': 'Bearer '+key}, allow_redirects=False) as response:
            assert response.status == 200, 'authenticated wake model download failed'
            data = await response.read()
        assert data and hashlib.sha256(data).hexdigest() == model['sha256'], 'wake model hash mismatch'
        sizes[engine] = len(data)
        if engine == 'micro_wake_word':
            manifest = json.loads(data)
            reference = manifest.get('model')
            assert isinstance(reference, str) and reference.endswith('.tflite'), 'manifest missing TFLite model'
            weights = model_url(url, reference)
            async with http.get(weights, allow_redirects=False) as response:
                assert response.status == 401, 'TFLite endpoint did not require authentication'
            async with http.get(weights, headers={'Authorization': 'Bearer '+key}, allow_redirects=False) as response:
                assert response.status == 200, 'authenticated TFLite download failed'
                assert await response.read(), 'empty TFLite model'
            # The contract hashes the manifest, not its referenced TFLite bytes.
    return sizes


class ModelError(Exception):
    pass


def _store(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
    Path(tmp.name).replace(path)


def _load_model(engine, data):
    if engine == 'open_wake_word':
        import onnx
        from google.protobuf.message import DecodeError
        try:
            model = onnx.load_model_from_string(data)
            onnx.checker.check_model(model)
            return model
        except (DecodeError, onnx.checker.ValidationError, ValueError) as exc:
            raise ModelError('load_failed') from exc

    import tflite
    try:
        if tflite.Model.ModelBufferHasIdentifier(data, 0):
            model = tflite.Model.GetRootAsModel(data, 0)
            if model.Version() == 3 and model.SubgraphsLength() and model.Subgraphs(0).InputsLength():
                return model
    except (IndexError, ValueError, struct.error) as exc:
        raise ModelError('load_failed') from exc
    raise ModelError('load_failed')


class WakeModels:
    """Device selection and verified fixtures for the simulated detector."""
    def __init__(self, root, server, device, engine):
        self.root, self.engine = root, engine
        identity = hashlib.sha256(f'{server}\0{device}\0{engine}'.encode()).hexdigest()
        self.selection = root / 'devices' / identity
        self.active = ('Hey Arya', None)
        self.model = None  # The jig's built-in Hey Arya simulation.
        if self.selection.exists():
            try:
                phrase, digest = json.loads(self.selection.read_text())
                if digest is None or re.fullmatch('[0-9a-f]{64}', digest) and self.cached(digest):
                    self.model = self.load_cached(digest) if digest else None
                    self.active = phrase, digest
            except (ModelError, ValueError, TypeError, OSError):
                pass  # An incomplete or damaged fixture falls back to the built-in phrase.

    def cached(self, digest):
        path = self.root / self.engine / digest
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            return False
        return self.engine != 'micro_wake_word' or path.with_suffix('.tflite').is_file()

    def load_cached(self, digest):
        path = self.root / self.engine / digest
        if self.engine == 'micro_wake_word':
            path = path.with_suffix('.tflite')
        return _load_model(self.engine, path.read_bytes())

    async def switch(self, http, server, key, word):
        phrase = word['phrase']
        model = word['models'].get(self.engine)
        if not model and phrase == self.active[0]:
            return
        if not model and phrase != 'Hey Arya':
            raise ModelError('model_unavailable')
        digest = model['sha256'] if model else None
        loaded = None
        if model and await asyncio.to_thread(self.cached, digest):
            try:
                loaded = await asyncio.to_thread(self.load_cached, digest)
            except (OSError, ModelError):
                pass  # Fetch a fresh copy after a failed cache read.
        if model and loaded is None:
            async def download(reference, base):
                url = model_url(base, reference)
                async with http.get(url, headers={'Authorization': 'Bearer '+key}, allow_redirects=False) as response:
                    if response.status != 200:
                        raise ModelError('download_failed')
                    return url, await response.read()
            try:
                url, data = await download(model['url'], server)
                if hashlib.sha256(data).hexdigest() != digest:
                    raise ModelError('hash_mismatch')
                if not data:
                    raise ModelError('load_failed')
                path = self.root / self.engine / digest
                if self.engine == 'micro_wake_word':
                    reference = json.loads(data)['model']
                    if not isinstance(reference, str) or not reference.endswith('.tflite'):
                        raise ModelError('load_failed')
                    _, weights = await download(reference, url)
                    loaded = await asyncio.to_thread(_load_model, self.engine, weights)
                    await asyncio.to_thread(_store, path.with_suffix('.tflite'), weights)
                else:
                    loaded = await asyncio.to_thread(_load_model, self.engine, data)
                await asyncio.to_thread(_store, path, data)
            except (KeyError, TypeError, ValueError) as exc:
                raise ModelError('load_failed') from exc
            except (aiohttp.ClientError, AssertionError) as exc:
                raise ModelError('download_failed') from exc
        _store(self.selection, json.dumps([phrase, digest]).encode())
        self.active = phrase, digest
        self.model = loaded
