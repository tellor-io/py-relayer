import os
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch

from src.threshold_relayer import ThresholdRelayer


class RelayerCooldownTests(unittest.TestCase):
    def test_unrelated_errors_do_not_pause_relaying(self):
        relayer = ThresholdRelayer()
        relayer._record_relay_failure(Exception("execution reverted"))
        self.assertEqual(relayer._funds_cooldown_remaining(), 0)

    def test_cooldown_configuration(self):
        for duration in (0, 120):
            with self.subTest(duration=duration), patch.dict(
                os.environ, {"INSUFFICIENT_FUNDS_COOLDOWN": str(duration)}
            ), patch("src.threshold_relayer.time.monotonic", return_value=10000):
                relayer = ThresholdRelayer()
                relayer._record_relay_failure(Exception("Insufficient funds for gas * price + value"))
                self.assertEqual(relayer._funds_cooldown_remaining(), duration)

    def test_oracle_and_validator_failures_pause_work_then_resume(self):
        for failure_source in ("oracle", "validator"):
            with self.subTest(failure_source=failure_source), ExitStack() as stack:
                stack.enter_context(patch.dict(os.environ, {
                    "QUERY_ID": "00" * 32, "QUERY_DATA": "", "CHECK_INTERVAL": "600",
                    "INSUFFICIENT_FUNDS_COOLDOWN": "3600",
                }, clear=True))
                clock = stack.enter_context(patch("src.threshold_relayer.time.monotonic", return_value=10000))
                evm = stack.enter_context(patch("src.threshold_relayer.EVMClient")).return_value
                evm.get_last_relayed_data.return_value = (None, None)
                error = Exception("Transaction failed: Insufficient funds to pay for gas fees")
                evm.update_oracle_data.side_effect = [(None, error), (Mock(), None)]
                valset = stack.enter_context(patch("src.threshold_relayer.handle_validator_set_update"))
                valset_results = iter([error, None] if failure_source == "validator" else [None, None])
                valset.side_effect = lambda evm: next(valset_results)
                chain = stack.enter_context(patch("src.threshold_relayer.get_layer_chain_status", return_value=(None, None)))
                stack.enter_context(patch("src.threshold_relayer.get_layer_chain_id", return_value=("layer", None)))
                stack.enter_context(patch("src.threshold_relayer.get_oracle_data_optimized", return_value=({}, None)))
                stack.enter_context(patch("src.threshold_relayer.emit_operator_event"))
                relayer = ThresholdRelayer()
                relayer.get_latest_agg_report = Mock(return_value=({}, None))
                relayer.determine_should_tip = Mock(return_value=(False, ""))
                relayer.determine_should_relay = Mock(return_value=(failure_source == "oracle", "heartbeat"))
                sleeps = []

                def sleep(seconds):
                    sleeps.append(seconds)
                    # Only two cycles may reach chain/RPC work: failure and recovery.
                    self.assertEqual(chain.call_count, 1 if len(sleeps) <= 2 else 2)
                    clock.return_value += seconds
                    if len(sleeps) == 3:
                        raise KeyboardInterrupt

                stack.enter_context(patch("src.threshold_relayer.sleep", side_effect=sleep))
                with self.assertRaises(KeyboardInterrupt):
                    relayer.start_relayer()
                self.assertEqual(sleeps, [600, 3000, 600])
                self.assertEqual(valset.call_count, 2)
                self.assertEqual(evm.update_oracle_data.call_count, 2 if failure_source == "oracle" else 0)


if __name__ == "__main__":
    unittest.main()
