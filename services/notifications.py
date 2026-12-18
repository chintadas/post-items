import logging
import requests
import config

logger = logging.getLogger(__name__)


def send_pushover(message: str):
    """Sends a push notification to your iPhone."""
    if not config.PUSHOVER_API_TOKEN or not config.PUSHOVER_USER_KEY:
        logger.info("Pushover credentials not configured; skipping notification.")
        return

    url = "https://api.pushover.net/1/messages.json"
    data = {
        "token": config.PUSHOVER_API_TOKEN,
        "user": config.PUSHOVER_USER_KEY,
        "message": message
    }
    try:
        response = requests.post(url, data=data, timeout=10)
        response.raise_for_status()
    except Exception as e:
        logger.error(f"Failed to send Pushover notification: {e}")


