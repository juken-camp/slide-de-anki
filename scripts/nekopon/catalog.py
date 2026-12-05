"""Build question-level records from the deployed Nekopon catalog, never from filenames alone."""
import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import re
import subprocess
import time
import boto3
from botocore.config import Config
from pathlib import Path

ORIGIN = 'https://pub-638367cb4e5344daaa606b170b683043.r2.dev/'
PATH = re.compile(r'(?:images_\d+|assets)/[\w/-]+/(question|answer)_([\da-z]+)\.(?:png|webp|jpe?g)(?:\?v=[a-f0-9]+)?$', re.ASCII)


def read(path):
    return json.loads(path.read_text()) if path.exists() else {}


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')) + '\n')


def manifest(source):
    script = (source / 'catalog.js').read_text().strip()
    entries = json.loads(script.removeprefix('window.QUIZ_CATALOG = ').removesuffix(';'))
    seen = set()
    for entry in entries:
        key = entry['id']
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', key) or entry['data'] != f'lessons/{key}.json' or key in seen:
            raise ValueError(f'Invalid lesson: {key}')
        seen.add(key)
        lesson = read(source / entry['data'])
        if lesson['id'] != key or len(lesson['cards']) != entry['count']:
            raise ValueError(f'Lesson mismatch: {key}')
        yield lesson


BUCKET = os.environ['R2_BUCKET']
s3 = boto3.client('s3', endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
                  aws_access_key_id=os.environ['R2_ACCESS_KEY_ID'], aws_secret_access_key=os.environ['R2_SECRET_ACCESS_KEY'],
                  region_name='auto', config=Config(retries={'max_attempts': 5, 'mode':'adaptive'}))


def image_bytes(path, etag):
    response = s3.get_object(Bucket=BUCKET, Key=path.split('?')[0], IfMatch=etag)
    with response['Body'] as stream:
        data = stream.read(16 * 1024 * 1024 + 1)
    if len(data) > 16 * 1024 * 1024:
        raise ValueError('Oversized image')
    return data


def ocr(image):
    from PIL import ImageOps
    scaled = ImageOps.grayscale(image)
    scaled.thumbnail((1500, 1000))
    stream = io.BytesIO()
    scaled.save(stream, 'PNG')
    result = subprocess.run(['tesseract', 'stdin', 'stdout', '-l', 'jpn+eng', '--psm', '11'],
                            input=stream.getvalue(), capture_output=True, check=True, timeout=60)
    return ' '.join(result.stdout.decode().split())[:1600]


def build_lesson(source, output, lesson, offline):
    from PIL import Image
    key = lesson['id']
    target = output / 'lessons' / (key + '.json')
    previous = {r['id']: r for r in read(target).get('cards', [])}
    grading = read(source / 'grading-data' / (key + '.json'))
    reviewed = {str(c['id']): c for c in grading.get('cards', [])}
    for correction in read(Path(__file__).with_name('verified-correction.json')):
        if correction.get('lesson_id') == key:
            reviewed.update({str(c['id']): c for c in correction['cards']})
    seen = set()
    rows = []
    for card in lesson['cards']:
        ident = str(card['id'])
        q, a = card['question'], card['answer']
        qm, am = PATH.fullmatch(q), PATH.fullmatch(a)
        if ident in seen or not qm or not am or qm[1] != 'question' or am[1] != 'answer' or qm[2] != am[2] or q.split('/')[0:-1] != a.split('/')[0:-1]:
            raise ValueError(f'Invalid pair: {key}:{ident}')
        seen.add(ident)
        g = reviewed.get(ident, {})
        same = g.get('question') == q and g.get('answer') == a
        qt = g.get('question_text', '') if same else ''
        at = g.get('answer_text', '') if same else ''
        qinfo, ainfo = [s3.head_object(Bucket=BUCKET, Key=path.split('?')[0]) for path in (q, a)]
        stamp = hashlib.sha256(json.dumps([3, qinfo['ETag'], ainfo['ETag'], card, qt, at], sort_keys=True).encode()).hexdigest()
        old = previous.get(ident, {})
        if old.get('stamp') == stamp and old.get('checked') and old.get('thumb'):
            old['original_bytes'] = qinfo['ContentLength']
            if 'preview_bytes' not in old:
                old['preview_bytes'] = s3.head_object(Bucket=BUCKET, Key='j-slides-v1/'+old['thumb'])['ContentLength']
            rows.append(old)
            continue
        row = dict(id=ident, question=q, answer=a, text=qt, solution=at, stamp=stamp,
                   hold=bool(card.get('requires_review') or card.get('source_answer_visible') is False) and not (same and g.get('verified_corrected_answer') is True and 'answer' in card.get('correctedFaces', [])))
        if not offline:
            qbytes = image_bytes(q,qinfo['ETag'])
            with Image.open(io.BytesIO(qbytes)) as image:
                image.load()
                if not qt:
                    row['text'] = ocr(image)
                image.thumbnail((240, 160))
                thumb = io.BytesIO()
                image.convert('RGB').save(thumb, 'WEBP', quality=62, method=4)
            # Decode both faces. Answer OCR is unnecessary for a reliable verbatim question.
            with Image.open(io.BytesIO(image_bytes(a,ainfo['ETag']))) as answer:
                answer.load()
                if not qt and len(row['text']) < 12:
                    row['text'] += ' ' + ocr(answer)
            content = thumb.getvalue()
            name = hashlib.sha256(content).hexdigest()[:32] + '.webp'
            s3.put_object(Bucket=BUCKET, Key='j-slides-v1/'+name, Body=content, ContentType='image/webp',
                          CacheControl='public,max-age=31536000,immutable')
            row.update(thumb=name, checked=True, original_bytes=len(qbytes), preview_bytes=len(content))
        rows.append(row)
    write(target, dict(subject=lesson['subject'], field=lesson['field'], cards=rows))


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('source', type=Path)
    p.add_argument('output', type=Path)
    p.add_argument('--shard', type=int, default=0)
    p.add_argument('--shards', type=int, default=1)
    p.add_argument('--offline', action='store_true')
    args = p.parse_args()
    lessons = sorted(manifest(args.source), key=lambda x: x['id'])
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        for _ in pool.map(lambda lesson: build_lesson(args.source,args.output,lesson,args.offline),
                          lessons[args.shard::args.shards]):
            pass
