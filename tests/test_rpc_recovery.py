import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from requests import HTTPError, Response
from web3 import Web3
from web3.providers.base import BaseProvider

from src.evm_client import EVMClient, is_rate_limit_error, send_transaction_with_retry
from src.evm_rpc import EvmRpcResolver


ADDRESS = "0x" + "11" * 20
ABI = [{"type": "function", "name": "validatorTimestamp", "stateMutability": "view",
        "inputs": [], "outputs": [{"name": "", "type": "uint256"}]},
       {"type": "function", "name": "update", "stateMutability": "nonpayable",
        "inputs": [{"name": "value", "type": "uint256"}], "outputs": []}]


class RecordingProvider(BaseProvider):
    def __init__(self, failures=None):
        super().__init__()
        self.failures = failures or {}
        self.calls = []

    def make_request(self, method, params):
        self.calls.append((method, params))
        if method in self.failures:
            raise self.failures[method]
        results = {"eth_call": "0x" + f"{42:064x}", "eth_chainId": "0x1",
                   "eth_getTransactionCount": "0x0", "eth_sendRawTransaction": "0x" + "22" * 32}
        return {"jsonrpc": "2.0", "id": 1, "result": results[method]}


def web3(failures=None):
    instance = Web3(RecordingProvider(failures))
    instance.middleware_onion.clear()
    return instance


class RPCRecoveryTests(unittest.TestCase):
    def test_rate_limits_do_not_match_gas_or_balance_numbers(self):
        for message in ["gas required exceeds allowance (42980)",
                        "Insufficient funds: needed 429, available 0"]:
            self.assertFalse(is_rate_limit_error(Exception(message)))
        for message in ["429 Client Error: Too Many Requests", "HTTP 429", "rate limit exceeded",
                        "Host has received too many requests"]:
            self.assertTrue(is_rate_limit_error(Exception(message)))
        response = Response()
        response.status_code = 429
        self.assertTrue(is_rate_limit_error(HTTPError(response=response)))

    def test_failed_contract_read_switches_provider_and_rebinds_all_contracts(self):
        old = web3({"eth_call": HTTPError("401 Client Error: Unauthorized")})
        new = web3()
        client = EVMClient()
        client.web3_instance = old
        client.web3_acct = SimpleNamespace(address=ADDRESS)
        client._evm_network = "ethereum"
        client._evm_resolver = Mock()
        client._evm_resolver.get_web3.side_effect = [old, new]
        for name in ("data_bridge_contract", "layer_user_contract", "token_bridge_contract"):
            setattr(client, name, old.eth.contract(address=ADDRESS, abi=ABI))

        self.assertEqual(client.get_data_bridge_validator_timestamp(), 42)
        client._evm_resolver.get_web3.assert_called_with("ethereum", prefer_next=True)
        self.assertEqual(new.eth.default_account, ADDRESS)
        for name in ("data_bridge_contract", "layer_user_contract", "token_bridge_contract"):
            contract = getattr(client, name)
            self.assertEqual(contract.address, ADDRESS)
            self.assertEqual(contract.functions.validatorTimestamp().call(), 42)
        self.assertEqual(len(old.provider.calls), 1)
        self.assertEqual(len(new.provider.calls), 4)

    def test_transaction_retry_builds_and_sends_using_new_provider(self):
        old = web3({"eth_chainId": HTTPError("429 Client Error: Too Many Requests")})
        new = web3()
        account = old.eth.account.from_key(b"\x01" * 32)
        function = old.eth.contract(address=ADDRESS, abi=ABI).functions.update(value=123)
        with patch("src.evm_client.time.sleep"):
            tx_hash, error = send_transaction_with_retry(
                old, account, function,
                {"from": account.address, "gas": 100000, "gasPrice": 1},
                refresh_web3_callback=lambda: (new, account), jitter=False,
            )
        self.assertIsNone(error)
        self.assertEqual(tx_hash, bytes.fromhex("22" * 32))
        self.assertEqual([m for m, _ in old.provider.calls], ["eth_getTransactionCount", "eth_chainId"])
        self.assertEqual([m for m, _ in new.provider.calls],
                         ["eth_getTransactionCount", "eth_chainId", "eth_sendRawTransaction"])

    def test_adapter_read_uses_rebound_contract_after_failover(self):
        old = web3({"eth_call": HTTPError("429 Client Error: Too Many Requests")})
        new = web3()
        client = EVMClient()
        client.web3_instance = old
        client.layer_user_contract = old.eth.contract(address=ADDRESS, abi=ABI)
        client._evm_network = "ethereum"
        client._evm_resolver = Mock()
        client._evm_resolver.get_web3.side_effect = [old, new]
        adapter = SimpleNamespace(
            get_last_relayed_data=lambda contract, query_id: contract.functions.validatorTimestamp(),
            decode_last_relayed_data=lambda data: {"timestamp": data},
        )
        with patch("src.contract_adapters.get_contract_adapter", return_value=adapter), patch(
            "src.contract_adapters.adapter_can_read_data", return_value=True
        ):
            self.assertEqual(client.get_last_relayed_data(), ({"timestamp": 42}, None))
        self.assertEqual(len(old.provider.calls), 1)
        self.assertEqual(len(new.provider.calls), 1)


class ResolverCacheTests(unittest.TestCase):
    def setUp(self):
        with patch("src.evm_rpc.load_config", return_value={
            "ethereum": {"rpcs": ["http://primary", "http://fallback"], "reset_interval_secs": 3600}
        }):
            self.resolver = EvmRpcResolver()

    def test_cache_expiry_and_explicit_failover(self):
        first, second = object(), object()
        with patch("src.evm_rpc.time.time", return_value=10000) as clock, patch.object(
            self.resolver, "_attempt_connect", return_value=first
        ) as connect:
            self.assertIs(self.resolver.get_web3("ethereum"), first)
            clock.return_value += 59
            self.assertIs(self.resolver.get_web3("ethereum"), first)
            self.assertEqual(connect.call_count, 1)
            clock.return_value += 1
            self.resolver.get_web3("ethereum")
            self.assertEqual(connect.call_count, 2)
            connect.return_value = second
            self.assertIs(self.resolver.get_web3("ethereum", prefer_next=True), second)
            connect.assert_called_with("http://fallback", 3000)

    def test_preferred_provider_reset_bypasses_cache(self):
        with patch("src.evm_rpc.time.time", return_value=10000) as clock, patch.object(
            self.resolver, "_attempt_connect", side_effect=[None, object(), object(), object()]
        ) as connect:
            self.resolver.get_web3("ethereum")
            clock.return_value = 13599
            self.resolver.get_web3("ethereum")
            connect.assert_called_with("http://fallback", 3000)
            clock.return_value = 13600
            self.resolver.get_web3("ethereum")
            connect.assert_called_with("http://primary", 3000)

    def test_failed_health_check_does_not_return_cached_provider(self):
        with patch("src.evm_rpc.time.time", return_value=10000) as clock, patch.object(
            self.resolver, "_attempt_connect", return_value=object()
        ) as connect:
            self.resolver.get_web3("ethereum")
            clock.return_value += 60
            connect.return_value = None
            with self.assertRaises(RuntimeError):
                self.resolver.get_web3("ethereum")
            with self.assertRaises(RuntimeError):
                self.resolver.get_web3("ethereum")


if __name__ == "__main__":
    unittest.main()
