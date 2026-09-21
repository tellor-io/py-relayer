import time
import os
import requests
from eth_abi import decode
from web3 import Web3
from src.layer_client import (
    query_latest_oracle_data,
    get_data_bridge_init_params,
    get_layer_latest_validator_timestamp,
    get_layer_chain_status,
    get_data_bridge_reset_params,
    get_attestation_data_before,
    get_current_power_threshold,
    get_oracle_proof,
    get_layer_connection_status,
    get_layer_chain_id,
    get_data_before,
    get_valset_by_timestamp,
    get_validator_checkpoint_params,
    get_valset_sigs,
    get_validator_set_index_by_timestamp,
    get_validator_timestamp_by_index,
    get_previous_validator_set_timestamp,
)
from src.evm_client import EVMClient  # Only import the class
from src.transformer import transform_data_bridge_init_params, transform_valset_update_params, transform_oracle_update_params, transform_data_bridge_reset_params
from src.email_client import send_email_alert
from src.layer_tx_client import request_attestations
from src.logger_utils import get_logger
from src.price_service_client import get_price_from_service
from src.backoff import poll_with_backoff
from eth_utils import decode_hex

logger = get_logger(__name__)

VALSET_SLEEP_TIME = 1

# Global variables for threshold relayer
next_heartbeat_time = 0
pending_heartbeat_time = 0
last_tip_time = 0

def get_oracle_data(query_id):
    """
    Get oracle data for a specific query ID from tellor chain
    and transform it for the EVM contract
    
    Args:
        query_id: The query ID to get data for
    
    Returns:
        tuple: (oracle_data, error)
    """
    logger.info(f"Getting oracle data for query ID {query_id}")
    
    # Get oracle data from Layer chain
    oracle_data_response, error = query_latest_oracle_data(query_id)
    if error:
        return None, f"Failed to get oracle data: {error}"
    
    # Transform oracle data for EVM contract
    oracle_update_params = transform_oracle_update_params(oracle_data_response)
    
    return oracle_update_params, None

def get_oracle_data_optimized(query_id, optimistic_delay=900, max_attestation_age=600, max_data_age=14400, min_stake_percentage=33, last_relayed_timestamp=0) -> tuple[dict, Exception]:
    """
    Gets oracle data based on TellorDataBank preferences
    
    Args:
        query_id: The query ID to get data for
        optimistic_delay: The delay to use for optimistic data
        max_attestation_age: The maximum age of an attestation
        max_data_age: The maximum age of a report
        min_stake_percentage: The minimum stake percentage to use for optimistic data
        last_relayed_timestamp: The aggregate timestamp of the last relayed data (milliseconds) (optional)

    Returns:
        A tuple containing the oracle data and an exception if an error occurs

    Algorithm:
    - get latest report attestation data
    - if consensus, use this
        - check if report is older than last_relayed_timestamp. If so, return error (need a tip)
        - check data age. if greater than max_data_age, return error (need a tip)
        - check attestation age. if greater than max_attestation_age, request new attestations for this and relay
    - if not consensus, check if lastConsensusTimestamp is less than optimistic_delay age. If so, use this.
        - if attestation age is greater than max_attestation_age, request new attestations for this and relay
    - otherwise, getDataBefore(now - optimistic_delay)
        - if this report has more stake than min_stake_percentage, request new attestations for this and relay
    """
    logger.debug(
        "Getting oracle data optimized query_id=%s optimistic_delay_s=%s max_attestation_age_s=%s max_data_age_s=%s min_stake_pct=%s last_relayed_ts_ms=%s",
        query_id,
        optimistic_delay,
        max_attestation_age,
        max_data_age,
        min_stake_percentage,
        last_relayed_timestamp,
    )
    ADD_A_TIP = "Add a tip."
    # get latest attestation data
    attest_data, e = get_attestation_data_before(query_id, int(time.time()) * 1000)
    if e:
        return None, Exception(f"No data found. {ADD_A_TIP}")
    
    # make sure the aggregate data is going forward in time
    if last_relayed_timestamp >= int(attest_data["timestamp"]):
        logger.debug(f"Latest report is >= last relayed timestamp. New data needed. Report timestamp: {attest_data['timestamp']} Last relayed timestamp: {last_relayed_timestamp}")
        return None, Exception(f"Latest report is >= last relayed timestamp. {ADD_A_TIP}")

    # determine which report to use
    opt_ts_ms = int(time.time() - optimistic_delay) * 1000 # optimistic timestamp
    if attest_data["last_consensus_timestamp"] == attest_data["timestamp"]:
        # is consensus
        logger.info(
            "Oracle selection: consensus report query_id=%s report_ts_ms=%s age_s=%.1f",
            query_id,
            int(attest_data.get("timestamp", 0)),
            (int(time.time() * 1000) - int(attest_data.get("timestamp", 0))) / 1000.0,
        )
    elif int(attest_data["last_consensus_timestamp"]) > opt_ts_ms:
        # last consensus timestamp is more recent than optimistic timestamp, use last consensus timestamp report
        # this report should never be too old, since MAX_DATA_AGE > OPTIMISTIC_DELAY
        # it should never be older than the last relayed timestamp. but it could be equal to it.
        logger.info(
            "Oracle selection: last-consensus report query_id=%s last_consensus_ts_ms=%s opt_cutoff_ts_ms=%s",
            query_id,
            int(attest_data.get("last_consensus_timestamp", 0)),
            opt_ts_ms,
        )
        if int(attest_data["last_consensus_timestamp"]) <= last_relayed_timestamp:
            # if any optimistic data exists between last_relayed_timestamp and now, we should just exit and relay it once it's
            # older than the optimistic timestamp, since we don't want to keep tipping for optimistic data that we can't immediately relay
            # TODO: check all reports between last_relayed_timestamp and now
            current_power_threshold, e = get_current_power_threshold()
            if e:
                return None, e
            if int(attest_data["aggregate_power"]) > int(current_power_threshold) * 3/2 * min_stake_percentage / 100:
                # latest report has enough stake to be relayed after the optimistic timestamp
                return None, Exception("Relay after latest report passes optimistic timestamp")
            
        attest_data, e = get_attestation_data_before(query_id, int(attest_data["last_consensus_timestamp"]) + 1)
        if e:
            return None, e
    else:
        # no consensus, get data before now - optimistic_delay
        logger.info(
            "Oracle selection: optimistic report query_id=%s opt_cutoff_ts_ms=%s last_consensus_ts_ms=%s",
            query_id,
            opt_ts_ms,
            int(attest_data.get("last_consensus_timestamp", 0)),
        )
        attest_data, e = get_attestation_data_before(query_id, opt_ts_ms)
        if e:
            logger.error(f"Error getting attestation data before {opt_ts_ms}: {e}")
            return None, Exception(f"Error getting attestation data before {opt_ts_ms}: {e} {ADD_A_TIP}")
        current_power_threshold, e = get_current_power_threshold()
        if e:
            return None, e
        if int(attest_data["aggregate_power"]) < int(current_power_threshold) * 3/2 * int(min_stake_percentage) / 100:
            # report has too little stake
            logger.warning("Report has too little stake")
            # TODO: implement tip, request new report?

            return None, Exception("Report has too little stake. Add a tip.")
    
    # make sure the aggregate data is going forward in time
    if int(attest_data["timestamp"]) <= last_relayed_timestamp:
        logger.debug(f"Aggregate data is going backward in time. Report timestamp: {attest_data['timestamp']} Last relayed timestamp: {last_relayed_timestamp}")
        return None, Exception(f"Aggregate data is going backward in time. {ADD_A_TIP}")
    
    # check report age
    if int(time.time()) * 1000 - int(attest_data["timestamp"]) > max_data_age * 1000:
        # report is too old, no good data
        return None, Exception(f"Report is too old. Add a tip. Report timestamp: {attest_data['timestamp']} Current timestamp: {int(time.time()) * 1000}")
    
    # check attestation age
    if int(time.time()) * 1000 - int(attest_data["attestation_timestamp"]) > max_attestation_age * 1000:
        # attestation is too old, request new attestations
        att_age_s = (int(time.time()) * 1000 - int(attest_data["attestation_timestamp"])) / 1000.0
        logger.warning(
            "Attestation is too old, requesting new attestations query_id=%s report_ts_ms=%s attestation_age_s=%.1f max_attestation_age_s=%s",
            query_id,
            int(attest_data.get("timestamp", 0)),
            att_age_s,
            max_attestation_age,
        )
        layer_status, e = get_layer_connection_status()
        if e:
            return None, e
        chain_id = layer_status.get("result").get("node_info").get("network")
        e = request_attestations(query_id, attest_data["timestamp"], os.getenv("LAYER_TX_CREATOR_ADDRESS"), os.getenv("LAYER_RPC_ENDPOINT"), chain_id)
        if e:
            return None, e
        sleep(3)

    # get the report and attestation data
    oracle_proof, e = get_oracle_proof_from_layer(query_id, attest_data["timestamp"])
    if e:
        return None, e
    
    # transform the oracle proof for the EVM contract
    oracle_update_params = transform_oracle_update_params(oracle_proof)

    return oracle_update_params, None

def update_user_oracle_data(query_id=None, contract_type="SimpleLayerUser", user_data=None):
    """
    Update oracle data for a specific query ID
    
    Args:
        query_id: The query ID to update
        contract_type: The type of contract to use (SimpleLayerUser, TestPriceFeedUser, etc.)
        user_data: Additional user-specific data needed by the adapter
    """
    if query_id is None:
        query_id = os.getenv("QUERY_ID")
    
    just_print = os.getenv("JUST_PRINT", "false").lower() == "true"
    logger.info(f"Updating oracle data for query ID {query_id} using {contract_type} contract...")
    
    # Initialize EVM client
    evm = EVMClient()
    evm.init_web3()
    
    # Get oracle data
    if contract_type == "TestPriceFeedUser":
        oracle_data, error = get_oracle_data_optimized(query_id)
    else:
        oracle_data, error = get_oracle_data(query_id)
    if error:
        logger.error(f"Error getting oracle data: {error}")
        return None, error
    
    if just_print:
        print_oracle_relay_for_etherscan(oracle_data["oracle_attestation_data"], oracle_data["current_validator_set"], oracle_data["sigs"])
        return None, None
    
    # Update oracle data using the appropriate contract
    tx_hash, e = evm.update_oracle_data(oracle_data, contract_type, user_data)
    if e:
        logger.error(f"Error updating oracle data: {e}")
        return None, e
    
    return tx_hash, None

def start_relayer():
    """Start the relayer process"""
    query_id = os.getenv("QUERY_ID")
    sleep_time = int(os.getenv("SLEEP_TIME", "600"))
    contract_type = os.getenv("CONTRACT_TYPE", "SimpleLayerUser")
    use_fixed_interval = os.getenv("FIXED_INTERVAL", "False").lower() == "true"
    
    logger.info(f"Starting relayer for query ID {query_id} using {contract_type} contract...")
    logger.info(f"Sleep time: {sleep_time} seconds")
    logger.info(f"Fixed interval mode: {use_fixed_interval}")

    evm = EVMClient()
    evm.init_web3()
    evm.setup_data_bridge_contract()
    
    while True:
        try:
            # Check layer chain status
            chain_status, error = get_layer_chain_status()
            if chain_status:
                logger.warning(f"Layer chain status: {chain_status}")
                if use_fixed_interval:
                    fixed_interval_sleep(sleep_time)
                else:
                    sleep(sleep_time)
                continue

            # Valset update
            e = handle_validator_set_update(evm)
            if e:
                logger.error(f"Error handling validator set update: {e}")
                if use_fixed_interval:
                    fixed_interval_sleep(sleep_time)
                else:
                    sleep(sleep_time)
                continue
            
            # Update oracle data
            user_trigger_timestamp = int(time.time())
            user_data = {"user_trigger_timestamp": user_trigger_timestamp}
            
            _, error = update_user_oracle_data(query_id, contract_type, user_data)
            if error:
                logger.error(f"Error updating oracle data: {error}")
                if use_fixed_interval:
                    fixed_interval_sleep(sleep_time)
                else:
                    sleep(sleep_time)
                continue
            
            
        except Exception as e:
            logger.error(f"Unexpected error: {e}")
        
        # Sleep until next relay
        if use_fixed_interval:
            logger.debug(f"Using fixed interval sleep ({sleep_time}s)")
            fixed_interval_sleep(sleep_time)
        else:
            logger.debug(f"Using regular sleep ({sleep_time}s)")
            sleep(sleep_time)



def data_bridge_init(evm) -> Exception:
    logger.info("Initializing TellorDataBridge...")
    checkpoint_params, e = get_data_bridge_init_params()
    if e:
        return e
    logger.debug(f"Checkpoint params: {checkpoint_params}")
    init_tx_params = transform_data_bridge_init_params(checkpoint_params)
    logger.debug(f"Init tx params: {init_tx_params}")
    init_tx = evm.init_data_bridge(init_tx_params)  # Use evm instance method
    logger.info(f"Init tx: {init_tx}")
    return None

def data_bridge_reset(evm: EVMClient) -> Exception:
    logger.info("Resetting TellorDataBridge...")
    checkpoint_params, e = get_data_bridge_reset_params()
    if e:
        return e
    logger.debug(f"Checkpoint params: {checkpoint_params}")
    reset_tx_params = transform_data_bridge_reset_params(checkpoint_params)
    logger.debug(f"Reset tx params: {reset_tx_params}")
    
    just_print = os.getenv("JUST_PRINT", "false").lower() == "true"
    if just_print:
        print_reset_for_etherscan(reset_tx_params)
        return None
    
    evm.reset_data_bridge_testnet(reset_tx_params)  # Use evm instance method
    return None

def _normalize_eth_address(address: str) -> str:
    return address.lower()

def _get_bridge_source_valset(evm: EVMClient, validator_timestamp: int) -> tuple[dict, Exception]:
    layer_source_valset, e = get_valset_by_timestamp(validator_timestamp)
    if e:
        return None, e
    source_checkpoint_params, e = get_validator_checkpoint_params(validator_timestamp)
    if e:
        return None, e

    bridge_power_threshold = int(evm.call_contract("data_bridge_contract", "powerThreshold"))
    bridge_checkpoint = evm.call_contract("data_bridge_contract", "lastValidatorSetCheckpoint")
    layer_power_threshold = int(source_checkpoint_params["power_threshold"])
    layer_checkpoint = Web3.to_bytes(hexstr=source_checkpoint_params["checkpoint"])
    if bridge_power_threshold != layer_power_threshold:
        return None, Exception(
            f"Bridge power threshold mismatch at timestamp {validator_timestamp}: "
            f"bridge={bridge_power_threshold} layer={layer_power_threshold}"
        )
    if bridge_checkpoint != layer_checkpoint:
        return None, Exception(
            f"Bridge checkpoint mismatch at timestamp {validator_timestamp}: "
            f"bridge={bridge_checkpoint.hex()} layer={source_checkpoint_params['checkpoint']}"
        )

    source_index, e = get_validator_set_index_by_timestamp(validator_timestamp)
    if e:
        return None, e
    if source_index is None or "index" not in source_index:
        return None, Exception(f"layer_client: Invalid source validator timestamp {validator_timestamp}")

    return {
        "timestamp": int(validator_timestamp),
        "validator_set": layer_source_valset["bridge_validator_set"],
        "power_threshold": layer_power_threshold,
        "index": int(source_index["index"]),
    }, None

def _reindex_signatures_into_source_order(
    source_validator_set: list[dict],
    target_prev_validator_set: list[dict],
    raw_target_signatures: list[str],
) -> list[str]:
    signatures_by_address = {}
    max_index = min(len(target_prev_validator_set), len(raw_target_signatures))
    for i in range(max_index):
        raw_signature = raw_target_signatures[i]
        if len(raw_signature) == 128:
            address = _normalize_eth_address(target_prev_validator_set[i]["ethereumAddress"])
            signatures_by_address[address] = raw_signature

    return [
        signatures_by_address.get(_normalize_eth_address(validator["ethereumAddress"]), "")
        for validator in source_validator_set
    ]

def _get_signed_power(validators: list[dict], sigs: list[dict]) -> int:
    total_power = 0
    max_index = min(len(validators), len(sigs))
    for i in range(max_index):
        if int(sigs[i]["v"]) != 0:
            total_power += int(validators[i]["power"])
    return total_power

def _build_candidate_valset_update(source_valset: dict, target_timestamp: int) -> tuple[dict, Exception]:
    valset_sigs, e = get_valset_sigs(target_timestamp)
    if e:
        return None, e
    valset_checkpoint, e = get_validator_checkpoint_params(target_timestamp)
    if e:
        return None, e
    previous_timestamp, e = get_previous_validator_set_timestamp(target_timestamp)
    if e:
        return None, e
    target_previous_valset, e = get_valset_by_timestamp(previous_timestamp)
    if e:
        return None, e

    source_aligned_signatures = _reindex_signatures_into_source_order(
        source_valset["validator_set"],
        target_previous_valset["bridge_validator_set"],
        valset_sigs.get("signatures", []),
    )
    candidate_params = {
        "valset_sigs": {"signatures": source_aligned_signatures},
        "valset_checkpoint": valset_checkpoint,
        "previous_valset": {"bridge_validator_set": source_valset["validator_set"]},
    }
    tx_params = transform_valset_update_params(candidate_params)
    signed_power = _get_signed_power(tx_params["current_validator_set"], tx_params["sigs"])
    return {
        "target_timestamp": int(target_timestamp),
        "signed_power": signed_power,
        "tx_params": tx_params,
    }, None

def _find_furthest_reachable_valset_update(source_valset: dict, latest_layer_timestamp: int) -> tuple[dict, Exception]:
    latest_index, e = get_validator_set_index_by_timestamp(latest_layer_timestamp)
    if e:
        return None, e
    if latest_index is None or "index" not in latest_index:
        return None, Exception(f"layer_client: Invalid latest validator timestamp {latest_layer_timestamp}")

    latest_index_value = int(latest_index["index"])
    for target_index in range(latest_index_value, source_valset["index"], -1):
        target_timestamp_response, e = get_validator_timestamp_by_index(target_index)
        if e:
            return None, e
        target_timestamp = int(target_timestamp_response["timestamp"])
        candidate, e = _build_candidate_valset_update(source_valset, target_timestamp)
        if e:
            return None, e
        logger.debug(
            "Evaluated valset target source_ts=%s target_ts=%s signed_power=%s threshold=%s",
            source_valset["timestamp"],
            target_timestamp,
            candidate["signed_power"],
            source_valset["power_threshold"],
        )
        if candidate["signed_power"] >= source_valset["power_threshold"]:
            return candidate, None
    return None, None

def update_to_latest_layer_validator_set(evm: EVMClient, data_bridge_validator_timestamp: str, layer_validator_timestamp: str) -> Exception:
    while int(data_bridge_validator_timestamp) < int(layer_validator_timestamp):
        source_valset, e = _get_bridge_source_valset(evm, int(data_bridge_validator_timestamp))
        if e:
            return e
        candidate, e = _find_furthest_reachable_valset_update(source_valset, int(layer_validator_timestamp))
        if e:
            return e
        if candidate is None:
            return Exception(
                f"No reachable validator-set relay found from bridge timestamp "
                f"{data_bridge_validator_timestamp} to latest layer timestamp {layer_validator_timestamp}"
            )

        logger.info(
            "Updating validator set source_ts=%s target_ts=%s signed_power=%s threshold=%s",
            source_valset["timestamp"],
            candidate["target_timestamp"],
            candidate["signed_power"],
            source_valset["power_threshold"],
        )
        _, e = evm.update_validator_set(candidate["tx_params"])  # Use evm instance method
        if e:
            return e
        logger.info("Submitted valset update tx")
        sleep(VALSET_SLEEP_TIME)
        layer_validator_timestamp, e = get_layer_latest_validator_timestamp()
        if e:
            return e
        data_bridge_validator_timestamp = evm.get_data_bridge_validator_timestamp()
        logger.debug(f"TellorDataBridge validator timestamp: {data_bridge_validator_timestamp}")

    logger.info("TellorDataBridge valset up to date with Layer valset")
    return None

def update_user_oracle_data_2(evm, query_id) -> Exception:
    logger.info("Updating oracle data...")
    oracle_proof, e = query_latest_oracle_data(query_id)
    if e:
        return e
    current_price_data_timestamp = evm.get_current_price_data_timestamp()  # Use evm instance method
    logger.debug(f"Current price data timestamp: {current_price_data_timestamp}")
    logger.debug(f"Oracle proof: {oracle_proof}")
    if int(oracle_proof["attestation_data"]["timestamp"]) > int(current_price_data_timestamp):
        logger.info("New oracle data available, updating...")
        
    return None

def check_layer_chain_status() -> Exception:
    if os.getenv("EMAIL_PASSWORD") is None:
        return None
    message, e = get_layer_chain_status()
    if message is not None:
        logger.warning(f"Layer chain status message: {message}")
        e = send_email_alert("Layer chain status alert", message)
        if e:
            return e
    return None

def handle_validator_set_update(evm) -> Exception:
    layer_validator_timestamp, e = get_layer_latest_validator_timestamp()
    if e:
        logger.error(f"Error getting latest Layer validator timestamp: {e}")
        return e
    logger.debug(f"Layer validator timestamp: {layer_validator_timestamp}")
    data_bridge_validator_timestamp = evm.get_data_bridge_validator_timestamp()
    logger.debug(f"TellorDataBridge validator timestamp: {data_bridge_validator_timestamp}")
    if int(data_bridge_validator_timestamp) < int(layer_validator_timestamp):
        logger.info("Updating to latest Layer validator set...")
        e = update_to_latest_layer_validator_set(evm, data_bridge_validator_timestamp, layer_validator_timestamp)
        if e:
            logger.error(f"Error updating to latest Layer validator set: {e}")
            return e
        
def sleep(seconds: int) -> None:
    logger.debug(f"Sleeping for {seconds} seconds")
    time.sleep(seconds)
    return None

def fixed_interval_sleep(interval_seconds: int, offset: int = 5) -> None:
    """
    Sleep for a fixed interval, starting from 1/1/2025 00:00:00 GMT
    """
    current_time = time.time()
    next_heartbeat_time = get_next_heartbeat_time(interval_seconds, offset)
    sleep_duration = next_heartbeat_time - current_time
    
    # Safety check to prevent negative sleep times
    if sleep_duration < 0:
        logger.warning(f"Calculated negative sleep duration: {sleep_duration:.2f}s, sleeping for 0")
        sleep_duration = 0
    
    logger.debug(f"Fixed interval sleep: {sleep_duration:.2f}s until next {interval_seconds}s boundary")
    time.sleep(sleep_duration)
    return None

def get_next_heartbeat_time(interval_seconds: int, offset: int = 5) -> int:
    """
    Get the next heartbeat time for a fixed interval
    The basis time is 1/1/2025 00:00:00 GMT, or 1735689600

    Args:
        interval_seconds: The interval in seconds
        offset: The offset in seconds

    Returns:
        The next heartbeat time
    """
    current_time = time.time()
    # Basis time is 1/1/2025 00:00:00 GMT, or 1735689600
    # Plus 5 seconds since sepolia's next block after 00:00:00 is consistently at 00:00:12
    # This gives time to be try to be included in the next eth block
    # TODO: make this offset configurable
    basis_time = 1735689600 + offset
    diff = current_time - basis_time
    next_heartbeat_time = int(diff / interval_seconds) * interval_seconds + interval_seconds + basis_time
    return next_heartbeat_time

def print_oracle_relay_for_etherscan(attest_data, validator_set, sigs):
    # Format _attestData
    query_id = "0x" + attest_data['queryId'].hex()
    report = attest_data['report']
    value = "0x" + report['value'].hex()
    
    report_formatted = f'["{value}","{report["timestamp"]}","{report["aggregatePower"]}","{report["previousTimestamp"]}","{report["nextTimestamp"]}","{report["lastConsensusTimestamp"]}"]'
    
    # Format _currentValidatorSet
    validators_formatted = "[" + ",".join(f'["{v["addr"]}","{v["power"]}"]' for v in validator_set) + "]"
    
    # Format _sigs
    sigs_formatted = "[" + ",".join(
        f'["{sig["v"]}","0x{sig["r"].hex()}","0x{sig["s"].hex()}"]' 
        for sig in sigs
    ) + "]"
    
    print("\n\n\n\n")
    print("===== START OF FORMATTED PARAMETERS FOR ETHERSCAN =====")
    print("\n1. _attestData (tuple):")
    print(f"1a. queryId:")
    print(query_id)
    print(f"1b. report (tuple):")
    print(report_formatted)
    print(f"1c. attestationTimestamp:")
    print(attest_data['attestationTimestamp'])
    print("\n2. _currentValidatorSet (tuple[]):")
    print(validators_formatted)
    print("\n3. _sigs (tuple[]):")
    print(sigs_formatted)
    print("\n===== END OF FORMATTED PARAMETERS FOR ETHERSCAN =====\n\n\n\n")

def print_reset_for_etherscan(reset_tx_params):
    from web3 import Web3
    
    power_threshold = reset_tx_params["power_threshold"]
    validator_timestamp = reset_tx_params["validator_timestamp"]
    validator_set_checkpoint = reset_tx_params["validator_set_checkpoint"]
    
    # Format individual parameters for etherscan
    print("\n\n\n\n")
    print("===== START OF FORMATTED PARAMETERS FOR ETHERSCAN =====")
    print("\n1. _powerThreshold (uint256):")
    print(power_threshold)
    print("\n2. _validatorTimestamp (uint256):")
    print(validator_timestamp)
    print("\n3. _validatorSetCheckpoint (bytes32):")
    print("0x" + validator_set_checkpoint.hex())
    print("\n====== END OF FORMATTED PARAMETERS FOR ETHERSCAN ======")
    
    # Generate function selector for guardianResetValidatorSet(uint256,uint256,bytes32)
    function_signature = "guardianResetValidatorSet(uint256,uint256,bytes32)"
    function_selector = Web3.keccak(text=function_signature)[:4]
    
    # Encode the parameters using eth_abi directly
    from eth_abi import encode
    encoded_params = encode(
        ["uint256", "uint256", "bytes32"],
        [power_threshold, validator_timestamp, validator_set_checkpoint]
    )
    
    # Combine function selector and encoded parameters
    full_calldata = function_selector.hex() + encoded_params.hex()
    
    print("\n\n\n\n============ COMPLETE TRANSACTION CALLDATA ============")
    print("\nFunction: \nguardianResetValidatorSet(uint256,uint256,bytes32)")
    print("\nComplete calldata (hex):")
    print(full_calldata)
    print("\n============= END OF TRANSACTION CALLDATA =============\n\n\n\n")

def get_current_price_from_api() -> tuple[float, Exception]:
    """
    Get the current price from the API or Layer chain
    """
    # Prefer telliot-feeds if configured (SpotPrice only for now)
    if (os.getenv("PRICE_SOURCE") or "").lower() == "telliot-feeds":
        try:
            from src.telliot_feeds_price import fetch_spot_price_from_telliot_feeds
            import asyncio

            query_id = os.getenv("QUERY_ID") or ""
            query_data = os.getenv("QUERY_DATA") or ""
            if query_id and query_data:
                coro = fetch_spot_price_from_telliot_feeds(query_id_hex=query_id, query_data_hex=query_data)
                try:
                    price, err = asyncio.run(coro)
                except RuntimeError:
                    # Handle "asyncio.run() cannot be called from a running event loop"
                    loop = asyncio.new_event_loop()
                    try:
                        price, err = loop.run_until_complete(coro)
                    finally:
                        loop.close()
                if err is None and price is not None:
                    logger.debug(f"Price from telliot-feeds: {price}")
                    return price, None
                if err is not None:
                    # Include stacktrace when possible for debugging integration issues
                    logger.exception("telliot-feeds price fetch failed", exc_info=err)
            else:
                logger.warning("telliot-feeds enabled but QUERY_ID/QUERY_DATA not set")
        except Exception as e:
            logger.exception(f"telliot-feeds price fetch error: {e}")

    # Prefer price-service if configured
    try:
        price, svc_err = get_price_from_service()
        if svc_err is None and price is not None:
            logger.debug(f"Price from price-service: {price}")
            return price, None
    except Exception as _:
        pass

    api_url = os.getenv("PRICE_API_URL")
    
    if api_url:
        try:
            response = requests.get(api_url, timeout=10)
            if response.status_code == 200:
                data = response.json()
                logger.debug(f"API response: {data}")
                # Handle different API response formats
                if "usd" in data:
                    logger.debug(f"Price from API: {data['usd']}")
                    return float(data["usd"]), None
                elif isinstance(data, list) and len(data) > 0 and "usd" in data[0]:
                    logger.debug(f"Price from API: {data[0]['usd']}")
                    return float(data[0]["usd"]), None
                # Handle CoinGecko format: {'bitcoin': {'usd': 116918}}
                elif isinstance(data, dict):
                    for coin_name, coin_data in data.items():
                        if isinstance(coin_data, dict) and "usd" in coin_data:
                            logger.debug(f"Price from API ({coin_name}): {coin_data['usd']}")
                            return float(coin_data["usd"]), None
                
                logger.warning(f"Unexpected API response format: {data}")
                return None, Exception(f"Unexpected API response format: {data}")
        except Exception as e:
            logger.warning(f"Failed to get price from API: {e}")
            return None, Exception(f"Failed to get price from API: {e}")
    
    # Fallback to Layer chain data
    logger.info("Falling back to Layer chain for current price")
    try:
        query_id = os.getenv("QUERY_ID")
        oracle_data, error = query_latest_oracle_data(query_id)
        if error:
            logger.error(f"Failed to get price from Layer: {error}")
            return None, error
        
        # Decode price from oracle data
        value_hex = oracle_data["attestation_data"]["aggregate_value"]
        value_bytes = decode_hex(value_hex)
        value_decoded = decode(["uint256"], value_bytes)
        return float(value_decoded[0])/10**18, None
    except Exception as e:
        logger.error(f"Failed to get price from Layer: {e}")
        return None, Exception(f"Failed to get price from Layer: {e}")

def get_oracle_proof_from_layer(query_id: str, timestamp: int) -> tuple[dict, Exception]:
    """
    Get oracle proof from layer by queryId and timestamp
    If checkpoint mismatch, request new attestations and retry
    """
    oracle_data, error = get_oracle_proof(query_id, timestamp)
    if error is None:
        return oracle_data, None
    if str(error) != "layer_client: Checkpoint mismatch":
        return None, error
    
    # request new attestations
    logger.info("Checkpoint mismatch; requesting attestations query_id=%s ts_ms=%s", query_id, timestamp)
    chain_id, e = get_layer_chain_id()
    if e:
        return None, e
    
    e = request_attestations(query_id, timestamp, os.getenv("LAYER_TX_CREATOR_ADDRESS"), os.getenv("LAYER_RPC_ENDPOINT"), chain_id)
    if e:
        return None, e
    # Attestations/checkpoint can take a couple blocks; poll quickly then back off.
    fast_attempts = int(os.getenv("ATTESTATION_FAST_ATTEMPTS", "8"))
    fast_sleep = float(os.getenv("ATTESTATION_FAST_SLEEP", "0.5"))
    max_sleep = float(os.getenv("ATTESTATION_MAX_SLEEP", "5"))
    timeout = float(os.getenv("ATTESTATION_WAIT_TIMEOUT", "30"))

    def _try_get_proof():
        proof, err = get_oracle_proof(query_id, timestamp)
        if err is None:
            return proof
        # retry only on expected transient errors
        err_s = str(err)
        if err_s in ("layer_client: Checkpoint mismatch", "layer_client: Insufficient attestation power"):
            return None
        raise err

    try:
        proof = poll_with_backoff(
            _try_get_proof,
            fast_attempts=fast_attempts,
            fast_sleep=fast_sleep,
            max_sleep=max_sleep,
            timeout=timeout,
            description="oracle proof after requesting attestations",
        )
        return proof, None
    except TimeoutError as te:
        return None, Exception(str(te))
    except Exception as e:
        return None, e

def get_latest_oracle_proof_from_layer(query_id: str) -> tuple[dict, Exception]:
    """
    Get latest oracle proof from layer by queryId
    If checkpoint mismatch, request new attestations and retry
    """
    current_time = int(time.time()) * 1000
    report, e = get_data_before(query_id, current_time)
    if e:
        return None, e
    if report is None or "timestamp" not in report:
        return None, Exception("layer_client: No data found")
    return get_oracle_proof_from_layer(query_id, report["timestamp"])
