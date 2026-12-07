"""Parameter-set repetition tests without hardware or network access."""
import json
import tempfile
import unittest
from pathlib import Path

from test_framework_runner import config_payload
from optimizer.config import load_optimizer_config, OptimizerConfigError
from optimizer.experiment_store import ExperimentStoreError, _config_sha256
from optimizer.framework_runner import ExecutionResult, FrameworkRunner, FrameworkRunnerError, RunExecutorError
from optimizer.strategies import observations_from_store


class SequenceExecutor:
    def __init__(self, results):
        self.results = iter(results)
        self.calls = []

    def execute(self, run):
        self.calls.append(run)
        result = next(self.results)
        if isinstance(result, Exception):
            raise result
        return ExecutionResult(ra_um=result, rz_um=result * 2,
                               print_time_seconds=result * 10,
                               cycle_id=f"cycle-{run.attempt_number}")


class RepetitionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / 'config.json'
        self.payload = config_payload(self.root / 'results', 'bayesian', total_runs=4)
        self.payload['repetitions_per_run'] = 3

    def config(self):
        self.path.write_text(json.dumps(self.payload))
        return load_optimizer_config(self.path)

    def test_mean_and_sequential_sets(self):
        self.payload['objective'] = 'Ra_um ** 2'
        executor = SequenceExecutor([1, 3, 5, 2, 4, 6])
        runner = FrameworkRunner.create(self.config(), executor)
        results = runner.run(max_runs=2)
        self.assertEqual([r.ra_um for r in results], [3, 4])
        self.assertEqual([r.objective_value for r in results], [9, 16])
        self.assertEqual(results[0].rz_um, 6)
        self.assertEqual(results[0].print_time_seconds, 30)
        self.assertEqual([r.run_number for r in executor.calls], [1, 1, 1, 2, 2, 2])
        self.assertEqual([r.attempt_number for r in executor.calls], [1, 2, 3, 1, 2, 3])
        self.assertTrue(all(r.parameters == executor.calls[0].parameters for r in executor.calls[:3]))
        self.assertEqual(len(observations_from_store(runner.store)), 2)
        self.assertEqual(len(runner.store.load_run(1).repetitions), 3)

    def test_resume_keeps_successful_measurements(self):
        config = self.config()
        failure = RunExecutorError('failed', retryable=True, failed_stage='measuring')
        runner = FrameworkRunner.create(config, SequenceExecutor([1, failure]))
        with self.assertRaises(FrameworkRunnerError):
            runner.execute_next()
        self.assertEqual(len(runner.store.load_run(1).repetitions), 1)
        executor = SequenceExecutor([3, 5])
        resumed = FrameworkRunner.resume(config, executor)
        result = resumed.run(max_runs=1, retry_failed=True)[0]
        self.assertEqual(result.ra_um, 3)
        self.assertEqual([r.attempt_number for r in executor.calls], [3, 4])
        self.assertEqual([r['Ra_um'] for r in result.repetitions], [1, 3, 5])

    def test_failure_does_not_publish_partial_mean(self):
        failure = RunExecutorError('failed', retryable=True, failed_stage='measuring')
        runner = FrameworkRunner.create(self.config(), SequenceExecutor([1, failure, failure]))
        result = runner.run(max_runs=1, automatic_retry=True)[0]
        self.assertTrue(result.is_penalty)
        self.assertIsNone(result.ra_um)
        self.assertEqual(len(result.repetitions), 1)

    def test_missing_optional_metric_is_not_averaged_from_subset(self):
        class Executor:
            def execute(self, run):
                return ExecutionResult(
                    ra_um=float(run.attempt_number),
                    rz_um=None if run.attempt_number == 2 else 10.0,
                )
        runner = FrameworkRunner.create(self.config(), Executor())
        result = runner.execute_next()
        self.assertEqual(result.ra_um, 2)
        self.assertIsNone(result.rz_um)
        self.assertIsNone(result.print_time_seconds)

    def test_restart_between_successful_repetitions(self):
        config = self.config()
        runner = FrameworkRunner.create(config, SequenceExecutor([1]))
        runner._execute_repetition()
        self.assertEqual(runner.store.load_run(1).status, "proposed")
        executor = SequenceExecutor([3, 5])
        result = FrameworkRunner.resume(config, executor).execute_next()
        self.assertEqual(result.ra_um, 3)
        self.assertEqual(len(executor.calls), 2)

    def test_validation_and_legacy_hash(self):
        for value in [0, -1, True, 1.5, '3']:
            self.payload['repetitions_per_run'] = value
            with self.assertRaises(OptimizerConfigError):
                self.config()
        self.payload.pop('repetitions_per_run')
        config = self.config()
        self.assertEqual(config.repetitions_per_run, 1)
        snapshot = config.as_dict()
        legacy = dict(snapshot)
        legacy.pop('repetitions_per_run')
        self.assertEqual(_config_sha256(snapshot), _config_sha256(legacy))
        FrameworkRunner.create(config, SequenceExecutor([]))
        self.payload['repetitions_per_run'] = 3
        with self.assertRaises(ExperimentStoreError):
            FrameworkRunner.resume(self.config(), SequenceExecutor([]))

    def test_final_measurement_survives_objective_error(self):
        self.payload['objective'] = '1 / (Ra_um - 3)'
        config = self.config()
        runner = FrameworkRunner.create(config, SequenceExecutor([1, 3, 5]))
        with self.assertRaises(FrameworkRunnerError):
            runner.execute_next()
        self.assertEqual(len(runner.store.load_run(1).repetitions), 3)
        runner.store.prepare_manual_resume(1)
        executor = SequenceExecutor([])
        resumed = FrameworkRunner.resume(config, executor)
        with self.assertRaises(FrameworkRunnerError):
            resumed.execute_next()
        self.assertEqual(executor.calls, [])
