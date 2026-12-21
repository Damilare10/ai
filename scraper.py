import logging
import requests
import config
import time
import utils
import random
from threading import Event

logger = logging.getLogger(__name__)

# TwitterAPI.io base URL
TWITTERAPI_BASE = "https://api.twitterapi.io"

# The shutdown applies to the service, not to a particular user or key.
_twitterapi_retired = Event()
_RETIRED_ERROR = "Error: TwitterAPI.io has shut down. No further fallback is available."


def _check_shutdown(response):
    if response.status_code != 410:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, dict) or body.get("code") != "service_discontinued":
        return False
    _twitterapi_retired.set()
    logger.warning("TwitterAPI.io has shut down (HTTP 410). Disabling this fallback for this process.")
    return True


def extract_tweet_for_ai(x_url: str) -> str:
    """
    Extract tweet data using vxtwitter API (no auth required).
    Primary method for tweet extraction.
    """
    # Convert the URL to vxtwitter API
    if "x.com" in x_url:
        api_url = x_url.replace("x.com", "api.vxtwitter.com")
    elif "twitter.com" in x_url:
        api_url = x_url.replace("twitter.com", "api.vxtwitter.com")
    else:
        return "Error: Invalid Twitter/X URL format"

    try:
        response = requests.get(api_url, timeout=10)
        if response.status_code == 200:
            tweet_data = response.json()

            # Extract from vxtwitter response structure
            tweet_text = tweet_data.get("text")
            # vxtwitter uses user_screen_name at top level
            author_handle = tweet_data.get("user_screen_name")

            if tweet_text and author_handle:
                return f"@{author_handle} | {tweet_text}"
            else:
                return f"Error: Could not extract tweet data (text={bool(tweet_text)}, author={bool(author_handle)})"
        else:
            return f"Error: vxtwitter API returned status {response.status_code}"
    except requests.exceptions.Timeout:
        return "Error: vxtwitter API request timed out"
    except Exception as e:
        return f"Error: vxtwitter request failed: {e}"


def _extract_from_tweet_obj(tweet_obj: dict):
    """
    Extract (text, username) from tweet object from either vxtwitter or TwitterAPI.io.
    Supports both shapes:
    - TwitterAPI.io: { text, author: { userName, username, ... }, ... }
    - vxtwitter:   { text, author: { screen_name, username, ... }, ... }
    """
    text = tweet_obj.get('text') or tweet_obj.get('full_text') or ''

    author = tweet_obj.get('author') or tweet_obj.get('user') or {}
    if isinstance(author, dict):
        username = (
            author.get('screen_name')
            or author.get('userName')
            or author.get('username')
            or author.get('name')
            or ''
        )
    else:
        username = ''

    return text, username


def get_tweet_text(tweet_id: str, user_id: int = None, tweet_url: str = None) -> str:
    """
    Fetch a single tweet's text.
    Primary method: vxtwitter API (if tweet_url provided)
    Fallback: TwitterAPI.io with credentials
    """
    # Try vxtwitter first if tweet_url is provided
    if tweet_url:
        logger.info(f"🔄 User {user_id}: Trying vxtwitter for tweet {tweet_id}")
        result = extract_tweet_for_ai(tweet_url)
        if not result.startswith("Error:"):
            logger.info(f"✅ Successfully fetched tweet {tweet_id} via vxtwitter")
            return result
        else:
            logger.warning(f"⚠️ vxtwitter failed for tweet {tweet_id}: {result}")

    # Fallback to TwitterAPI.io
    if _twitterapi_retired.is_set():
        return _RETIRED_ERROR
    creds = utils.get_scraping_credentials(user_id)

    if not creds:
        return "Error: No fallback configured. Provide a full tweet URL for vxtwitter."

    random.shuffle(creds)
    errors = []

    for attempt, cred in enumerate(creds):
        if _twitterapi_retired.is_set():
            return _RETIRED_ERROR
        if attempt > 0:
            time.sleep(2)

        api_key = cred.get("api_key", "").strip()
        if not api_key:
            errors.append("Missing API Key")
            continue

        key_hint = api_key[:6] + "..."
        logger.info(f"🔄 User {user_id}: Fetching tweet {tweet_id} via TwitterAPI.io")

        try:
            response = requests.get(
                f"{TWITTERAPI_BASE}/twitter/tweets",
                headers={"X-API-Key": api_key},
                params={"tweet_ids": tweet_id},
                timeout=15
            )

            if _check_shutdown(response):
                return _RETIRED_ERROR

            if response.status_code == 429:
                logger.warning(f"⚠️ Rate limit hit (Key: {key_hint})")
                errors.append("RateLimit")
                time.sleep(1)
                continue

            if response.status_code in (401, 403):
                logger.error(f"❌ Auth error (Key: {key_hint}): {response.status_code}")
                errors.append(f"AuthError-{response.status_code}")
                continue

            if response.status_code == 404:
                return f"Error: Tweet {tweet_id} not found (deleted or private)"

            response.raise_for_status()
            data = response.json()

            if data.get('status') == 'error':
                logger.warning(f"API returned error: {data.get('message')} (Key: {key_hint})")
                errors.append(f"APIError: {data.get('message', 'unknown')}")
                continue

            tweets = data.get('tweets', [])
            if not tweets:
                logger.warning(f"Empty tweet list for {tweet_id} (Key: {key_hint})")
                errors.append("EmptyResponse")
                continue

            text, username = _extract_from_tweet_obj(tweets[0])
            if text:
                logger.info(f"✅ Successfully scraped tweet {tweet_id}")
                if username:
                    return f"@{username} | {text}"
                return text

            errors.append("EmptyText")

        except requests.exceptions.Timeout:
            logger.error(f"Timeout for tweet {tweet_id} (Key: {key_hint})")
            errors.append("Timeout")
            continue

        except Exception as e:
            logger.error(f"Error with key {key_hint}: {e}")
            errors.append(f"{type(e).__name__}: {e}")
            continue

    error_summary = ", ".join(errors)
    logger.error(f"❌ All accounts failed for tweet {tweet_id}. Errors: {error_summary}")
    return f"Error: All accounts exhausted/rate limited. Details: {error_summary}"


def get_tweets_batch(tweet_ids: list[str], user_id: int = None, rotation_index: int = 0, tweet_urls: dict = None) -> dict[str, str]:
    """
    Batch-fetch tweets.
    Primary: vxtwitter individual calls (reliable, free)
    Fallback: TwitterAPI.io for any failures
    Returns: { "tweet_id": "@username | text", ... }

    Args:
        tweet_ids: List of tweet IDs to fetch
        user_id: User ID for logging/credentials
        rotation_index: For round-robin credential selection
        tweet_urls: Optional dict mapping tweet_id -> full URL for vxtwitter calls
    """
    results = {}
    failed_ids = []
    
    # ----- Primary path: Try vxtwitter for each tweet individually -----
    if tweet_ids:
        logger.info(f"🔄 User {user_id}: Attempting vxtwitter for {len(tweet_ids)} tweets individually")
        
        # Process in smaller batches to avoid overwhelming the API
        batch_size = 5  # Process 5 tweets at a time
        vxtwitter_results = {}
        
        for i in range(0, len(tweet_ids), batch_size):
            batch_ids = tweet_ids[i:i + batch_size]
            logger.info(f"Processing vxtwitter batch {i//batch_size + 1}/{(len(tweet_ids) + batch_size - 1)//batch_size} ({len(batch_ids)} tweets)")
            
            for tid in batch_ids:
                try:
                    # If we have the URL, use it; otherwise construct from ID
                    if tweet_urls and tid in tweet_urls:
                        url = tweet_urls[tid]
                        # Ensure URL has https:// scheme
                        if not url.startswith('http'):
                            url = f'https://{url}'
                        # Convert URL correctly without double-replacement
                        if "x.com" in url:
                            api_url = url.replace("x.com", "api.vxtwitter.com")
                        elif "twitter.com" in url:
                            api_url = url.replace("twitter.com", "api.vxtwitter.com")
                        else:
                            api_url = f"https://api.vxtwitter.com/status/{tid}"
                    else:
                        # Fallback: try with just the ID (won't work, need username)
                        api_url = f"https://api.vxtwitter.com/status/{tid}"
                    
                    response = requests.get(api_url, timeout=10)
                    if response.status_code == 200:
                        data = response.json()
                        if isinstance(data, dict) and not data.get('error'):
                            text = data.get('text')
                            username = data.get('user_screen_name')
                            if text and username:
                                vxtwitter_results[tid] = f"@{username} | {text}"
                                continue
                    
                    failed_ids.append(tid)
                except Exception as e:
                    logger.warning(f"vxtwitter individual call failed for {tid}: {e}")
                    failed_ids.append(tid)
                
                # Small delay between requests to be respectful to the API
                time.sleep(0.2)
            
            # Progress update for large batches
            if len(tweet_ids) > 10:
                success_count = len(vxtwitter_results)
                logger.info(f"vxtwitter progress: {success_count}/{len(tweet_ids)} tweets fetched so far")
        
        # Merge vxtwitter results
        results.update(vxtwitter_results)
        
        if vxtwitter_results:
            logger.info(f"✅ vxtwitter batch: {len(vxtwitter_results)}/{len(tweet_ids)} tweets fetched individually")
        if len(failed_ids) == len(tweet_ids):
            logger.warning("All vxtwitter calls failed")
        
        if results:
            logger.info(f"✅ vxtwitter batch: {len(results)}/{len(tweet_ids)} tweets fetched individually")
        if not failed_ids:
            return results  # All success via vxtwitter!
    
    # ----- Fallback: TwitterAPI.io for remaining failures -----
    if _twitterapi_retired.is_set():
        return results
    if not failed_ids:
        failed_ids = tweet_ids
    
    logger.info(f"⚠️ Falling back to TwitterAPI.io for {len(failed_ids)} tweets")
    creds = utils.get_scraping_credentials(user_id)
    if not creds:
        logger.error("No scraping credentials found.")
        return results  # Return what we got from vxtwitter at least

    # Round-robin credential selection
    cred_idx = rotation_index % len(creds)
    attempt_order = list(range(len(creds)))
    attempt_order = attempt_order[cred_idx:] + attempt_order[:cred_idx]

    rate_limit_count = 0
    auth_error_count = 0
    total_attempts = len(attempt_order)

    for idx in attempt_order:
        if _twitterapi_retired.is_set():
            return results
        cred = creds[idx]
        api_key = cred.get("api_key", "").strip()
        if not api_key:
            auth_error_count += 1
            continue

        key_hint = api_key[:6] + "..."
        logger.info(f"🔄 User {user_id}: Batch ({len(failed_ids)} tweets) via Account #{idx+1}")

        try:
            # TwitterAPI.io supports comma-separated IDs in a single request
            ids_param = ",".join(failed_ids)
            response = requests.get(
                f"{TWITTERAPI_BASE}/twitter/tweets",
                headers={"X-API-Key": api_key},
                params={"tweet_ids": ids_param},
                timeout=20
            )

            if _check_shutdown(response):
                # _all_failed would make the caller wait 15 minutes and retry.
                return results

            if response.status_code == 429:
                logger.warning(f"⚠️ Rate limit (Key: {key_hint}). Failing over...")
                rate_limit_count += 1
                time.sleep(1)
                continue

            if response.status_code in (401, 403):
                logger.warning(f"⛔ Auth error {response.status_code} (Key: {key_hint})")
                auth_error_count += 1
                continue

            response.raise_for_status()
            data = response.json()

            if data.get('status') == 'error':
                logger.warning(f"API error: {data.get('message')} (Key: {key_hint})")
                continue

            tweets = data.get('tweets', [])
            if not tweets:
                logger.warning(f"Empty batch response (Key: {key_hint})")
                continue

            twitterapi_results = {}
            for tweet_obj in tweets:
                tid = str(tweet_obj.get('id', ''))
                text, username = _extract_from_tweet_obj(tweet_obj)
                if tid and text:
                    twitterapi_results[tid] = f"@{username} | {text}" if username else text

            logger.info(f"✅ Scraped {len(twitterapi_results)}/{len(failed_ids)} tweets via TwitterAPI.io.")
            results.update(twitterapi_results)  # Merge with vxtwitter results
            return results  # Success, return immediately

        except requests.exceptions.Timeout:
            logger.error(f"Batch timeout (Key: {key_hint})")
            continue

        except Exception as e:
            logger.error(f"Batch error (Key: {key_hint}): {e}")
            continue

    total_failures = rate_limit_count + auth_error_count
    if total_failures >= total_attempts:
        logger.warning(f"🛑 ALL {total_attempts} accounts failed (Rate: {rate_limit_count}, Auth: {auth_error_count})")
        if results:
            return results  # Return what we got from vxtwitter
        return {"_all_failed": True}

    return results  # Return merged results from vxtwitter + TwitterAPI.io