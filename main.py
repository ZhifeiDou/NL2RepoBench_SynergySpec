from logging_config import get_logger
import json
import test_data_service
from runner_dispatcher import start_batch

logger = get_logger(__name__)



if __name__ == '__main__':
    logger.info("Start Running benchmark batch")

    # Load test data
    test_data_service.read_all_test_data()

    with open("config.json", 'r', encoding='utf-8') as f:
        conf = json.load(f)

    # Dispatch tasks per their `runner` and `arm` fields (defaults: openhands/baseline).
    start_batch(conf)

    logger.info("Benchmark batch finished")

