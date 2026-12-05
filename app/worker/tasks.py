"""Asynchronous support-ticket processing with Redis deduplication."""
import logging
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import httpx

from celery.exceptions import MaxRetriesExceededError, Retry
from app.core.celery_app import celery_app
from app.services.idempotency import TicketLease

# The prefork worker hard limit is shorter than the Redis lease.
TASK_SOFT_LIMIT = 450
TASK_HARD_LIMIT = 480
from app.services.llm_service import generate_rag_answer
from app.services.zendesk import note_exists, note_marker, post_comment_to_ticket

logger = logging.getLogger(__name__)


def retry_delay(response: httpx.Response) -> int:
    """Honor Retry-After seconds or HTTP-date, bounded to one hour."""
    header = response.headers.get("Retry-After")
    if not header:
        return 60
    try:
        seconds = int(header)
    except ValueError:
        try:
            when = parsedate_to_datetime(header)
            if when.tzinfo is None:
                return 60
            seconds = int((when - datetime.now(timezone.utc)).total_seconds()) + 1
        except (ValueError, TypeError, OverflowError):
            return 60
    return max(1, min(seconds, 3600))



@celery_app.task(
    name="process_support_ticket", bind=True, max_retries=3,
    acks_late=True, reject_on_worker_lost=True,
    soft_time_limit=TASK_SOFT_LIMIT, time_limit=TASK_HARD_LIMIT,
)
def process_ticket_task(self, ticket_id: int, user_query: str):
    lease = None
    try:
        lease = TicketLease(ticket_id, user_query)
        state = lease.acquire()
        if state == "completed":
            return {"status": "already_processed", "ticket_id": ticket_id}
        if state == "busy":
            # Another worker owns the lease. Retry rather than silently lose the job.
            raise self.retry(countdown=lease.retry_after())
        try:
            marker = note_marker(ticket_id, user_query)
            if note_exists(ticket_id, marker):
                lease.complete()
                return {"status": "already_processed", "ticket_id": ticket_id}
            answer = generate_rag_answer(user_query)
            lease.renew()
            post_comment_to_ticket(ticket_id, f"{answer}\n\n{marker}")
            lease.complete()
            return {"status": "success", "ticket_id": ticket_id}
        except Exception:
            try:
                lease.release()
            except Exception as cleanup_error:
                logger.warning("Ticket %s lease release failed: %s", ticket_id, type(cleanup_error).__name__)
            raise
    except (Retry, MaxRetriesExceededError):
        raise
    except (ValueError, httpx.HTTPStatusError) as exc:
        if isinstance(exc, httpx.HTTPStatusError) and (exc.response.status_code == 429 or exc.response.status_code >= 500):
            logger.warning("Temporary Zendesk HTTP failure for ticket %s", ticket_id)
            raise self.retry(exc=exc, countdown=retry_delay(exc.response))
        logger.error("Permanent processing failure for ticket %s: %s", ticket_id, type(exc).__name__)
        raise
    except Exception as exc:
        logger.warning("Ticket %s processing failed: %s", ticket_id, type(exc).__name__)
        raise self.retry(exc=exc, countdown=60)
    finally:
        if lease is not None:
            try:
                lease.close()
            except Exception as cleanup_error:
                logger.warning("Ticket %s Redis close failed: %s", ticket_id, type(cleanup_error).__name__)
