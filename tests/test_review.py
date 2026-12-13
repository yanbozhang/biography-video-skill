import contextlib
import io
import json
from pathlib import Path
from unittest.mock import patch

from test_core import Workspace
from biography_video.cli import main
from biography_video.models import Storyboard
from biography_video.providers.demo import DemoProvider
from biography_video.runner import Runner
from biography_video.store import atomic_json, file_hash
from biography_video.prompts import compile_video
from biography_video import media


class ReviewTests(Workspace):
    def setUp(self):
        super().setUp()
        p, _ = self.project()
        atomic_json(self.root / 'project.json', p.model_dump(mode='json'))
        self.film = self.root / 'film.mp4'
        self.film.write_bytes(b'test only')
        atomic_json(self.root / 'qc-evidence.json', {'identity': 'pass'})
        self.result = {'path': str(self.film), 'sha256': file_hash(self.film),
                       'demo': False, 'status': 'REVIEW_REQUIRED', 'project_fingerprint': 'current',
                       'qc_evidence_sha256': file_hash(self.root / 'qc-evidence.json')}
        atomic_json(self.root / 'result.json', self.result)
        atomic_json(self.root / 'state.json', {'status': 'READY', 'project_fingerprint': 'current'})

    def approve(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return main(['approve', '--out', str(self.root), '--reviewer', 'reviewer',
                         '--note', 'actual review', '--confirm-identity-and-facts'])

    def test_human_review_binds_exact_film(self):
        self.assertEqual(self.approve(), 0)
        result = json.loads((self.root / 'result.json').read_text())
        self.assertEqual(result['status'], 'DELIVERED')
        self.assertEqual(result['human_review']['sha256'], file_hash(self.film))

    def test_demo_cannot_be_approved(self):
        self.result.update(demo=True, status='DEMO_ONLY')
        atomic_json(self.root / 'result.json', self.result)
        self.assertEqual(self.approve(), 1)

    def test_modified_evidence_or_film_invalidates_review(self):
        self.film.write_bytes(b'modified')
        self.assertEqual(self.approve(), 1)
        self.film.write_bytes(b'test only')
        atomic_json(self.root / 'qc-evidence.json', {'identity': 'fail'})
        self.assertEqual(self.approve(), 1)

    def test_new_failed_run_cannot_approve_old_film(self):
        p, s = self.project()
        runner = Runner(p, s, DemoProvider(s, self.root / 'provider'), self.root, self.root / 'input')
        try:
            with patch.object(runner, 'preflight', side_effect=ValueError('missing input')):
                with self.assertRaises(ValueError):
                    runner.run()
            self.assertEqual(json.loads((self.root / 'state.json').read_text())['status'], 'FAILED')
            self.assertEqual(json.loads((self.root / 'result.json').read_text())['status'], 'STALE')
            self.assertEqual(self.approve(), 1)
        finally:
            runner.close()


class DirectionTests(Workspace):
    def board(self):
        p, s = self.project()
        provider = DemoProvider(s, self.root / 'provider')
        payload = {'events': [e.model_dump(mode='json') for e in p.events], 'style': 'realistic',
                   'durations': [5], 'audio_seconds': {e.id: 4 for e in p.events}}
        return p, s, Storyboard.model_validate(provider.chat('DIRECTOR', json.dumps(payload))), payload

    def test_seconds_are_sent_and_never_silently_truncated(self):
        p, s, board, _ = self.board()
        text = compile_video(board.shots[0], 1000)
        for second in range(5):
            self.assertIn(f'{second}-{second+1}s', text)
        with self.assertRaisesRegex(ValueError, '上限'):
            compile_video(board.shots[0], 10)

    def test_sound_cue_outside_event_fails_before_video_jobs(self):
        from biography_video.models import SoundCue
        p, s, board, payload = self.board()
        p.sound_cues = [SoundCue(event_id=p.events[0].id, file='fx.wav', offset_seconds=4, duration_seconds=2)]
        with self.assertRaisesRegex(ValueError, '音效'):
            board.check(p, s, payload['audio_seconds'])

    def test_long_audio_cannot_hide_short_video(self):
        with patch('biography_video.media.probe', return_value={
            'format': {'duration': '5'}, 'streams': [{'codec_type': 'video', 'duration': '1'}]
        }):
            self.assertEqual(media.video_duration(Path('fixture.mp4')), 1)
        with patch('biography_video.media.probe', return_value={
            'format': {'duration': '5'}, 'streams': [{'codec_type': 'audio', 'duration': '5'}]
        }):
            with self.assertRaises(ValueError):
                media.video_duration(Path('fixture.mp4'))
