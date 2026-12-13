"""Exercise the real FFmpeg pipeline using synthetic fixtures, never paid models."""
import argparse
import json
from pathlib import Path

from biography_video.cli import demo_input
from biography_video.models import Project, Settings
from biography_video.providers.demo import DemoProvider
from biography_video.runner import Runner
from biography_video.store import atomic_json
from biography_video import media


def check(root: Path, style: str):
    project_path, config_path = demo_input(root / 'input', style)
    p = Project.model_validate_json(project_path.read_text())
    s = Settings.model_validate_json(config_path.read_text())
    provider = DemoProvider(s, root / 'demo-provider')
    provider.speech('synthetic music bed', root / 'input' / 'music.wav')
    provider.speech('synthetic cue', root / 'input' / 'cue.wav')
    raw = p.model_dump(mode='json')
    raw.update(music='music.wav', pronunciations={'入学': '入雪'}, sound_cues=[{
        'event_id': 'event_1', 'file': 'cue.wav', 'offset_seconds': 1,
        'duration_seconds': 1, 'gain_db': -18}])
    p = Project.model_validate(raw)
    atomic_json(project_path, p.model_dump(mode='json'))
    runner = Runner(p, s, provider, root, project_path.parent)
    calls = []
    speech = provider.speech
    def record(text, dest):
        calls.append(text)
        speech(text, dest)
    provider.speech = record
    try:
        first = runner.run()
        assert first['status'] == 'DEMO_ONLY' and not first['identity_certified']
        assert first['frames'] == 360 and first['seconds'] == 15
        info = media.probe(Path(first['path']))
        audio = next(s for s in info['streams'] if s['codec_type'] == 'audio')
        assert audio['channels'] == 2 and audio['sample_rate'] == '48000'
        assert abs(float(info['format']['duration']) - 15) < .1
        assert any('入雪' in t for t in calls)
        assert '入学' in Path(first['path']).with_name('subtitles.srt').read_text()
        before = runner.store.db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]
        # A fresh Runner also verifies persisted recovery, not just in-memory reuse.
        runner.close()
        provider = DemoProvider(s, root / 'demo-provider')
        def forbid(*args, **kwargs):
            raise AssertionError('resume must not invoke generation again')
        provider.chat = provider.image = provider.speech = provider.submit_video = forbid
        runner = Runner(p, s, provider, root, project_path.parent)
        second = runner.run()
        assert first['sha256'] == second['sha256']
        assert before == runner.store.db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]
        assert len(runner.qc_evidence) == 9
        report = {'style': style, 'frames': second['frames'], 'seconds': second['seconds'],
                  'status': second['status'], 'stereo_mix': True, 'sound_cues': True,
                  'pronunciations_preserve_subtitles': True, 'resume_new_submissions': 0,
                  'jobs': before, 'film': second['path'], 'sha256': second['sha256']}
        atomic_json(root / 'integration-check.json', report)
        return report
    finally:
        runner.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    for style in ('realistic', 'chibi'):
        print(json.dumps(check(args.out.resolve() / style, style), ensure_ascii=False), flush=True)
