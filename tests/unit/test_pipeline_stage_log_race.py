"""Regression test: PipelineModule.last_stage_log must be per-attempt.

A single pipeline instance is shared across every network of its type, and
scan_and_connect runs one attempt per card in parallel — so two SSIDs on the
same AP (e.g. both WPA2) drive the SAME module instance concurrently. The
stage log used to live on the instance (``self.last_stage_log``), so parallel
attempts clobbered each other's log: an attempt on one SSID would display the
stages — including the credential-lookup SSID — of a sibling attempt on the
same AP (observed as "No known credential for <other SSID>" under the wrong
attempt).

The fix backs the log with thread-local storage. ``_try_network`` reads
``module.last_stage_log`` in the same thread that ran ``connect()``, so each
attempt sees only its own log. These tests pin that behaviour.
"""

import threading

import pytest

from vasili import PipelineModule


def _module():
    # Minimal construction: no cards, no stages, no persisted layout. We are
    # exercising the stage-log storage, not the pipeline phases.
    return PipelineModule(card_manager=None, stages=[], pipeline_config=None)


@pytest.mark.unit
class TestPipelineStageLogRace:

    def test_stage_log_is_isolated_between_threads(self):
        """Two concurrent 'attempts' on one shared module must not cross-talk."""
        module = _module()
        entries_per_thread = 500
        results: dict[str, list] = {}
        barrier = threading.Barrier(2)

        def attempt(tag):
            # Mirror connect(): reset this attempt's log, then append stages.
            module.last_stage_log = []
            barrier.wait()  # maximise interleaving with the sibling attempt
            for i in range(entries_per_thread):
                module.last_stage_log.append({'ssid': tag, 'i': i})
            # Capture exactly as _try_network does — in this same thread.
            results[tag] = list(module.last_stage_log)

        t1 = threading.Thread(target=attempt, args=('DevNet-LL',))
        t2 = threading.Thread(target=attempt, args=('Wtf3',))
        t1.start(); t2.start()
        t1.join(); t2.join()

        for tag, log in results.items():
            assert len(log) == entries_per_thread, (
                f'{tag}: expected {entries_per_thread} entries, got {len(log)}'
            )
            foreign = [e for e in log if e['ssid'] != tag]
            assert not foreign, (
                f'{tag} attempt captured {len(foreign)} stage entries from a '
                f'sibling attempt — stage log is not per-attempt'
            )

    def test_stage_log_defaults_empty_and_resettable(self):
        module = _module()
        # Lazy default is an empty list, usable without an explicit reset.
        assert module.last_stage_log == []
        module.last_stage_log.append({'stage': 'x'})
        assert len(module.last_stage_log) == 1
        module.last_stage_log = []  # per-attempt reset
        assert module.last_stage_log == []

    def test_separate_instances_do_not_share(self):
        """Distinct pipeline instances keep independent logs (same thread)."""
        a, b = _module(), _module()
        a.last_stage_log = []
        b.last_stage_log = []
        a.last_stage_log.append({'stage': 'a'})
        assert a.last_stage_log == [{'stage': 'a'}]
        assert b.last_stage_log == []
