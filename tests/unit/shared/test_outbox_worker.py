"""Tests for OutboxProcessor (SPEC-15 Req. 2, 3)."""
import logging
import uuid
from unittest.mock import AsyncMock

import pytest

from src.shared.domain.module_errors import ModuleRequestError, ModuleUnavailableError
from src.shared.infrastructure.db.models.outbox import Outbox
from src.shared.infrastructure.worker.outbox_worker import OutboxProcessor


@pytest.fixture
def mock_repos():
    outbox_repo = AsyncMock()
    order_ref_repo = AsyncMock()
    sales_client = AsyncMock()
    return outbox_repo, order_ref_repo, sales_client


@pytest.mark.asyncio
async def test_notify_sales_payment_success(mock_repos):
    outbox_repo, order_ref_repo, sales_client = mock_repos
    sales_client.notify_payment.return_value = {"pedidoId": "PED-1", "nuevoEstado": "PAGADO"}
    processor = OutboxProcessor(outbox_repo, order_ref_repo, sales_client)

    job = Outbox(
        id=uuid.uuid4(),
        type="NOTIFY_SALES_PAYMENT",
        payload={"order_id": "PED-1", "payment_data": {"transaccionId": "SIM-1"}},
        status="PENDING",
        attempts=0,
    )

    success = await processor.process_one(job)
    assert success is True
    sales_client.notify_payment.assert_awaited_once_with(
        "PED-1", {"transaccionId": "SIM-1"}, correlation_id=None
    )
    order_ref_repo.actualizar_estado.assert_awaited_once_with("PED-1", "PAID_NOTIFIED")
    outbox_repo.marcar_procesado.assert_awaited_once_with(job.id)


@pytest.mark.asyncio
async def test_request_cancellation_success(mock_repos):
    outbox_repo, order_ref_repo, sales_client = mock_repos
    processor = OutboxProcessor(outbox_repo, order_ref_repo, sales_client)

    job = Outbox(
        id=uuid.uuid4(),
        type="REQUEST_CANCELLATION",
        payload={"order_id": "PED-2", "motivo": "PAGO_NO_COMPLETADO"},
        status="PENDING",
        attempts=0,
    )

    success = await processor.process_one(job)
    assert success is True
    sales_client.cancel_order.assert_awaited_once_with(
        "PED-2",
        motivo="PAGO_NO_COMPLETADO",
        comentario="Tiempo límite de espera agotado; cancelado por el canal",
        correlation_id=None,
    )
    order_ref_repo.actualizar_estado.assert_awaited_once_with("PED-2", "CANCELLED")
    outbox_repo.marcar_procesado.assert_awaited_once_with(job.id)


@pytest.mark.asyncio
async def test_permanent_error_409_marks_failed_immediately(mock_repos):
    outbox_repo, order_ref_repo, sales_client = mock_repos
    sales_client.notify_payment.side_effect = ModuleRequestError("sales", 409, "ESTADO_INVALIDO")

    processor = OutboxProcessor(outbox_repo, order_ref_repo, sales_client)

    job = Outbox(
        id=uuid.uuid4(),
        type="NOTIFY_SALES_PAYMENT",
        payload={"order_id": "PED-3"},
        status="PENDING",
        attempts=0,
    )

    success = await processor.process_one(job)
    assert success is False
    assert job.status == "FAILED"
    assert job.attempts == 5
    outbox_repo.marcar_reintento.assert_not_awaited()


@pytest.mark.asyncio
async def test_transient_error_schedules_retry(mock_repos):
    outbox_repo, order_ref_repo, sales_client = mock_repos
    sales_client.notify_payment.side_effect = ModuleUnavailableError("sales", "Timeout")

    processor = OutboxProcessor(outbox_repo, order_ref_repo, sales_client)

    job = Outbox(
        id=uuid.uuid4(),
        type="NOTIFY_SALES_PAYMENT",
        payload={"order_id": "PED-4"},
        status="PENDING",
        attempts=0,
    )

    success = await processor.process_one(job)
    assert success is False
    outbox_repo.marcar_reintento.assert_awaited_once()


@pytest.mark.asyncio
async def test_transient_error_log_does_not_leak_exception_message(mock_repos, caplog):
    outbox_repo, order_ref_repo, sales_client = mock_repos
    secret = "postgresql://user:S3CR3T@db/x"
    sales_client.notify_payment.side_effect = RuntimeError(f"connection failed: {secret}")
    processor = OutboxProcessor(outbox_repo, order_ref_repo, sales_client)
    job = Outbox(
        id=uuid.uuid4(),
        type="NOTIFY_SALES_PAYMENT",
        payload={"order_id": "PED-4"},
        status="PENDING",
        attempts=0,
    )

    with caplog.at_level(logging.DEBUG):
        success = await processor.process_one(job)

    assert success is False
    outbox_repo.marcar_reintento.assert_awaited_once()
    for record in caplog.records:
        assert "S3CR3T" not in record.getMessage()
        assert "S3CR3T" not in (record.exc_text or "")
        assert record.exc_info is None
    assert "S3CR3T" not in caplog.text
    assert str(job.id) in caplog.text
    assert "RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_send_email_delegates_to_notification_service(mock_repos):
    outbox_repo, order_ref_repo, sales_client = mock_repos
    notif_svc = AsyncMock()
    processor = OutboxProcessor(
        outbox_repo, order_ref_repo, sales_client, notification_service=notif_svc
    )

    job_id = uuid.uuid4()
    job = Outbox(
        id=job_id,
        type="SEND_EMAIL",
        payload={"order_id": "PED-EMAIL-1", "resend_number": 0},
        status="PENDING",
        attempts=0,
    )

    success = await processor.process_one(job)
    assert success is True
    notif_svc.handle_send_email_task.assert_awaited_once()
    task_arg = notif_svc.handle_send_email_task.call_args[0][0]
    assert task_arg.id == job_id
    assert task_arg.payload["order_id"] == "PED-EMAIL-1"


@pytest.mark.asyncio
async def test_process_pending_batch(mock_repos):
    outbox_repo, order_ref_repo, sales_client = mock_repos
    job1 = Outbox(
        id=uuid.uuid4(),
        type="NOTIFY_SALES_PAYMENT",
        payload={"order_id": "PED-BATCH-1"},
        status="PENDING",
        attempts=0,
    )
    job2 = Outbox(
        id=uuid.uuid4(),
        type="REQUEST_CANCELLATION",
        payload={"order_id": "PED-BATCH-2"},
        status="PENDING",
        attempts=0,
    )
    outbox_repo.listar_pendientes.side_effect = [[job1], [job2], []]

    processor = OutboxProcessor(outbox_repo, order_ref_repo, sales_client)
    count = await processor.process_pending_batch(limit=10)
    assert count == 2
    assert sales_client.notify_payment.await_count == 1
    assert sales_client.cancel_order.await_count == 1



def _job(job_type="NOTIFY_SALES_PAYMENT", payload=None):
    return Outbox(
        id=uuid.uuid4(),
        type=job_type,
        payload=payload or {"order_id": "PED-C"},
        status="PENDING",
        attempts=0,
    )


@pytest.mark.asyncio
async def test_batch_commits_once_per_job_and_after_marking_state(mock_repos):
    outbox_repo, order_ref_repo, sales_client = mock_repos
    events: list[str] = []
    outbox_repo.marcar_procesado.side_effect = lambda *_: events.append("processed")
    uow = AsyncMock()
    uow.commit.side_effect = lambda: events.append("commit")
    outbox_repo.listar_pendientes.side_effect = [[_job()], [_job("REQUEST_CANCELLATION")], []]

    processor = OutboxProcessor(outbox_repo, order_ref_repo, sales_client, uow=uow)
    assert await processor.process_pending_batch(limit=10) == 2

    assert events == ["processed", "commit", "processed", "commit"]
    # One job per transaction keeps the SKIP LOCKED row lock until its own commit.
    assert all(call.kwargs["limite"] == 1 for call in outbox_repo.listar_pendientes.call_args_list)


@pytest.mark.asyncio
async def test_retry_and_permanent_failure_states_are_committed(mock_repos):
    outbox_repo, order_ref_repo, sales_client = mock_repos
    sales_client.notify_payment.side_effect = [
        ModuleUnavailableError("sales", "Timeout"),
        ModuleRequestError("sales", 409, "ESTADO_INVALIDO"),
    ]
    uow = AsyncMock()
    failing = _job()
    outbox_repo.listar_pendientes.side_effect = [[_job()], [failing], []]

    processor = OutboxProcessor(outbox_repo, order_ref_repo, sales_client, uow=uow)
    assert await processor.process_pending_batch() == 0

    outbox_repo.marcar_reintento.assert_awaited_once()
    assert failing.status == "FAILED"
    assert uow.commit.await_count == 2


@pytest.mark.asyncio
async def test_unexpected_error_rolls_back_and_propagates(mock_repos):
    outbox_repo, order_ref_repo, sales_client = mock_repos
    uow = AsyncMock()
    outbox_repo.listar_pendientes.side_effect = RuntimeError("connection lost")

    processor = OutboxProcessor(outbox_repo, order_ref_repo, sales_client, uow=uow)
    with pytest.raises(RuntimeError):
        await processor.process_pending_batch()

    uow.rollback.assert_awaited_once()
    uow.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_email_grace_is_forwarded_to_the_repository(mock_repos):
    from datetime import timedelta

    outbox_repo, order_ref_repo, sales_client = mock_repos
    outbox_repo.listar_pendientes.return_value = []
    grace = timedelta(seconds=30)

    processor = OutboxProcessor(outbox_repo, order_ref_repo, sales_client, uow=AsyncMock(), email_grace=grace)
    await processor.process_pending_batch()

    outbox_repo.listar_pendientes.assert_awaited_once_with(limite=1, email_gracia=grace)


@pytest.mark.asyncio
async def test_direct_worker_late_payment_cancels_without_confirmation(mock_repos):
    outbox_repo, order_ref_repo, sales_client = mock_repos
    sales_client.notify_payment.return_value = {"pedidoId": "PED-1", "nuevoEstado": "ANULADO"}
    notifications = AsyncMock()
    processor = OutboxProcessor(outbox_repo, order_ref_repo, sales_client, notification_service=notifications)
    job = Outbox(
        id=uuid.uuid4(),
        type="NOTIFY_SALES_PAYMENT",
        payload={"order_id": "PED-1", "payment_data": {"transaccionId": "SIM-1"}},
        status="PENDING",
        attempts=0,
    )

    assert await processor.process_one(job) is True

    order_ref_repo.actualizar_estado.assert_awaited_once_with("PED-1", "CANCELLED")
    notifications.enqueue_confirmation.assert_not_awaited()
    outbox_repo.marcar_procesado.assert_awaited_once_with(job.id)


@pytest.mark.asyncio
async def test_direct_worker_paid_payment_enqueues_the_confirmation_once(mock_repos):
    outbox_repo, order_ref_repo, sales_client = mock_repos
    sales_client.notify_payment.return_value = {"pedidoId": "PED-1", "nuevoEstado": "PAGADO"}
    notifications = AsyncMock()
    processor = OutboxProcessor(outbox_repo, order_ref_repo, sales_client, notification_service=notifications)
    job = Outbox(
        id=uuid.uuid4(),
        type="NOTIFY_SALES_PAYMENT",
        payload={"order_id": "PED-1", "payment_data": {"transaccionId": "SIM-1"}},
        status="PENDING",
        attempts=0,
    )

    assert await processor.process_one(job) is True

    order_ref_repo.actualizar_estado.assert_awaited_once_with("PED-1", "PAID_NOTIFIED")
    notifications.enqueue_confirmation.assert_awaited_once_with("PED-1")


@pytest.mark.asyncio
async def test_direct_worker_409_not_cancellable_confirmed_anulado_is_processed(mock_repos):
    outbox_repo, order_ref_repo, sales_client = mock_repos
    sales_client.cancel_order.side_effect = ModuleRequestError("sales", 409, "PEDIDO_NO_ANULABLE")
    sales_client.get_order_as_service.return_value = {"estado": "ANULADO"}
    processor = OutboxProcessor(outbox_repo, order_ref_repo, sales_client)
    job = Outbox(
        id=uuid.uuid4(), type="REQUEST_CANCELLATION", payload={"order_id": "PED-2"}, status="PENDING", attempts=0
    )

    assert await processor.process_one(job) is True

    order_ref_repo.actualizar_estado.assert_awaited_once_with("PED-2", "CANCELLED")
    outbox_repo.marcar_procesado.assert_awaited_once_with(job.id)


@pytest.mark.asyncio
async def test_direct_worker_409_not_cancellable_not_anulado_fails_permanently(mock_repos):
    outbox_repo, order_ref_repo, sales_client = mock_repos
    sales_client.cancel_order.side_effect = ModuleRequestError("sales", 409, "PEDIDO_NO_ANULABLE")
    sales_client.get_order_as_service.return_value = {"estado": "ENTREGADO"}
    outbox_repo.session = AsyncMock()
    processor = OutboxProcessor(outbox_repo, order_ref_repo, sales_client)
    job = Outbox(
        id=uuid.uuid4(), type="REQUEST_CANCELLATION", payload={"order_id": "PED-2"}, status="PENDING", attempts=0
    )

    assert await processor.process_one(job) is False

    assert job.status == "FAILED"
    order_ref_repo.actualizar_estado.assert_not_awaited()
