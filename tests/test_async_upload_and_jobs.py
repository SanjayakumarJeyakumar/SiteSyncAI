import asyncio
from datetime import datetime, timezone
from io import BytesIO
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi import HTTPException, UploadFile
from fastapi.routing import APIRoute
from PIL import Image
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from starlette.datastructures import Headers

os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_PORT", "5432")
os.environ.setdefault("DB_NAME", "sitesync_test")
os.environ.setdefault("DB_USER", "sitesync_test")
os.environ.setdefault("DB_PASSWORD", "sitesync_test")

import backend.api.routes.projects as projects_routes
import backend.main as main_module
from backend.models.inference_job import InferenceJob, InferenceJobStatus
from backend.models.inspection import Inspection
from backend.models.project_file import ProjectFile
import backend.services.inference_job_service as job_service
import backend.worker.inference_worker as worker_module
from backend.worker.inference_worker import GPUInferenceWorker, WorkerConfig


def _encode_image(fmt: str = "PNG", size: tuple[int, int] = (24, 16), color=(10, 80, 150)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color=color).save(buf, format=fmt)
    return buf.getvalue()


def _make_upload(raw_bytes: bytes, filename: str = "site.png", content_type: str = "image/png") -> UploadFile:
    return UploadFile(
        filename=filename,
        file=BytesIO(raw_bytes),
        headers=Headers({"content-type": content_type}),
    )


def _mock_db_with_flush():
    added: list[object] = []
    db = MagicMock()
    db.add = lambda obj: added.append(obj)

    async def fake_flush():
        now = datetime.now(timezone.utc)
        for obj in added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()
            if getattr(obj, "created_at", None) is None and hasattr(obj, "created_at"):
                obj.created_at = now

    db.flush = AsyncMock(side_effect=fake_flush)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    return db, added


class TestApiStartupSeparation(unittest.IsolatedAsyncioTestCase):
    async def test_lifespan_does_not_load_ai_models_or_require_cuda(self):
        conn = MagicMock()
        select_res = MagicMock()
        select_res.scalar_one.return_value = 1
        conn.execute = AsyncMock(return_value=select_res)
        connect_cm = MagicMock()
        connect_cm.__aenter__ = AsyncMock(return_value=conn)
        connect_cm.__aexit__ = AsyncMock(return_value=False)

        fake_engine = MagicMock()
        fake_engine.connect.return_value = connect_cm

        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "storage" / "uploads"
            processed_dir = Path(tmp) / "storage" / "processed"
            with (
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "PROCESSED_DIR", processed_dir),
                patch.object(main_module, "engine", fake_engine),
                patch.object(main_module, "close_database", AsyncMock()) as close_db_mock,
                patch.object(main_module.torch.cuda, "is_available", return_value=False),
                patch(
                    "backend.services.construction_vision_pipeline.ConstructionVisionPipeline",
                    side_effect=AssertionError("API must not instantiate AI pipeline"),
                ),
            ):
                async with main_module.lifespan(main_module.app):
                    self.assertTrue(uploads_dir.is_dir())
                    self.assertTrue(processed_dir.is_dir())
                    health = main_module.health_check()
                    self.assertEqual(health["status"], "healthy")
                    self.assertEqual(health["inference_mode"], "async_worker")
                    self.assertIs(health["models_loaded"], False)
                    self.assertIs(health["gpu_available"], False)

                close_db_mock.assert_awaited_once()


class TestAsyncUploadAndIdempotency(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.role_patch = patch.object(
            main_module,
            "require_project_role",
            AsyncMock(return_value="owner"),
        )
        self.role_patch.start()
        self.addCleanup(self.role_patch.stop)

    def test_upload_route_registered_with_202_status(self):
        upload_routes = [
            r for r in main_module.app.routes
            if isinstance(r, APIRoute) and r.path == "/api/v1/images/upload" and "POST" in r.methods
        ]
        self.assertEqual(len(upload_routes), 1)
        self.assertEqual(upload_routes[0].status_code, 202)

    async def test_valid_upload_enqueues_job_returns_202_contract_and_runs_no_inference(self):
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        zone = SimpleNamespace(id=uuid4(), name="North Apron")
        zone_res = MagicMock()
        zone_res.scalar_one_or_none.return_value = zone

        db, added = _mock_db_with_flush()
        db.execute = AsyncMock(return_value=zone_res)
        raw = _encode_image("PNG", (32, 24))
        storage_uuid = uuid4()

        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "storage" / "uploads"
            processed_dir = Path(tmp) / "storage" / "processed"
            uploads_dir.mkdir(parents=True)
            processed_dir.mkdir(parents=True)

            with (
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "PROCESSED_DIR", processed_dir),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
                patch.object(main_module, "uuid4", return_value=storage_uuid),
                patch.object(main_module, "get_upload_bundle_by_idempotency_key", AsyncMock(return_value=None)),
            ):
                resp = await main_module.upload_construction_image(
                    project_id=str(project.id),
                    zone_id=str(zone.id),
                    notes="Column check",
                    prompt_profile="structural",
                    idempotency_key="req-abc-1",
                    file=_make_upload(raw, filename="DJI_0100.png"),
                    db=db,
                    current_user=user,
                )

            pf = next(x for x in added if isinstance(x, ProjectFile))
            insp = next(x for x in added if isinstance(x, Inspection))
            job = next(x for x in added if isinstance(x, InferenceJob))

            # Separate identifiers verified
            self.assertEqual(resp.image_id, pf.id)
            self.assertNotEqual(str(resp.image_id), str(storage_uuid))
            self.assertEqual(resp.saved_filename, f"{storage_uuid}.png")
            self.assertEqual(resp.inspection_id, insp.id)
            self.assertEqual(resp.job_id, job.id)
            self.assertEqual(resp.job_status, InferenceJobStatus.QUEUED)
            self.assertEqual(job.prompt_profile, "structural")
            self.assertEqual(job.processing_version, "pipeline_v1")
            self.assertEqual(job.idempotency_key, "req-abc-1")
            self.assertFalse(resp.idempotent_replay)

            # Original file written; processed dir untouched by API
            self.assertEqual((uploads_dir / f"{storage_uuid}.png").read_bytes(), raw)
            self.assertEqual(list(processed_dir.iterdir()), [])
            db.commit.assert_awaited_once()

            # Verify standalone worker can process the API-created ProjectFile + InferenceJob!
            def fake_worker_pipeline(image_path: str, output_dir: str, prompt_profile: str):
                out = Path(output_dir)
                out.mkdir(parents=True, exist_ok=True)
                (out / "object_001_mask.png").write_bytes(b"mask")
                (out / "annotated_image.jpg").write_bytes(b"ann")
                (out / "segmented_overlay.jpg").write_bytes(b"ovl")
                (out / "results.json").write_text(
                    '{"has_segmented_overlay": true, "objects": [{"object_id": "object_001", "mask_path": "object_001_mask.png"}]}',
                    encoding="utf-8",
                )
                return {}

            worker = GPUInferenceWorker(
                config=WorkerConfig(worker_id="compat-worker"),
                session_factory=MagicMock(),
                pipeline=SimpleNamespace(models_loaded=True, process_image=fake_worker_pipeline),
                uploads_dir=uploads_dir,
                processed_dir=processed_dir,
            )
            job.status = InferenceJobStatus.PROCESSING
            job.attempts = 1
            job.worker_id = "compat-worker"
            job.lease_expires_at = datetime(2099, 1, 1, tzinfo=timezone.utc)

            async def fake_finalize(session, *, job_id, worker_id, claimed_attempts, publish_artifacts_fn):
                publish_artifacts_fn()
                return True

            with (
                patch.object(worker_module, "load_job_image", AsyncMock(return_value=pf)),
                patch.object(worker_module, "finalize_job_succeeded", AsyncMock(side_effect=fake_finalize)),
            ):
                worker_result = await worker.process_job(job)

            self.assertEqual(worker_result, "SUCCEEDED")
            self.assertTrue((processed_dir / str(storage_uuid) / "annotated_image.jpg").is_file())
            self.assertTrue((processed_dir / str(storage_uuid) / "segmented_overlay.jpg").is_file())

    async def test_idempotency_replay_conflict_cross_project_and_concurrent_race(self):
        project_a = SimpleNamespace(id=uuid4())
        project_b = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        raw1 = _encode_image("PNG", (20, 20), color="red")
        raw2 = _encode_image("PNG", (20, 20), color="blue")

        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "storage" / "uploads"
            uploads_dir.mkdir(parents=True)
            stored_file = uploads_dir / f"{uuid4()}.png"
            stored_file.write_bytes(raw1)

            pf = ProjectFile(
                id=uuid4(),
                project_id=project_a.id,
                uploaded_by=user.id,
                original_filename="site.png",
                stored_filename=stored_file.name,
                file_type=main_module.ProjectFileType.SITE_IMAGE,
                file_format="png",
                mime_type="image/png",
                storage_path=str(stored_file),
                file_size=len(raw1),
            )
            insp = Inspection(id=uuid4(), project_id=project_a.id, image_id=pf.id, zone_id=None, notes="Gate A")
            job = InferenceJob(
                id=uuid4(),
                project_id=project_a.id,
                image_id=pf.id,
                status=InferenceJobStatus.QUEUED,
                prompt_profile="general",
                processing_version="pipeline_v1",
                idempotency_key="same-key",
                created_at=datetime.now(timezone.utc),
            )

            # 1) Same key + matching request -> replay returns original job, creates no new file/row
            db_replay, added_replay = _mock_db_with_flush()
            with (
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project_a)),
                patch.object(
                    main_module,
                    "get_upload_bundle_by_idempotency_key",
                    AsyncMock(return_value=(job, pf, insp, None)),
                ),
            ):
                replay = await main_module.upload_construction_image(
                    project_id=str(project_a.id),
                    notes="Gate A",
                    prompt_profile="general",
                    idempotency_header="same-key",
                    file=_make_upload(raw1),
                    db=db_replay,
                    current_user=user,
                )

            self.assertEqual(replay.job_id, job.id)
            self.assertEqual(replay.image_id, pf.id)
            self.assertTrue(replay.idempotent_replay)
            self.assertEqual(added_replay, [])
            db_replay.commit.assert_not_awaited()
            self.assertEqual(len(list(uploads_dir.iterdir())), 1)

            # 2) Same key + different image bytes -> 409 Conflict
            with (
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project_a)),
                patch.object(
                    main_module,
                    "get_upload_bundle_by_idempotency_key",
                    AsyncMock(return_value=(job, pf, insp, None)),
                ),
            ):
                with self.assertRaises(HTTPException) as ctx_diff_img:
                    await main_module.upload_construction_image(
                        project_id=str(project_a.id),
                        notes="Gate A",
                        prompt_profile="general",
                        idempotency_header="same-key",
                        file=_make_upload(raw2),
                        db=MagicMock(),
                        current_user=user,
                    )
            self.assertEqual(ctx_diff_img.exception.status_code, 409)

            # 3) Same key + different prompt_profile -> 409 Conflict
            with (
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project_a)),
                patch.object(
                    main_module,
                    "get_upload_bundle_by_idempotency_key",
                    AsyncMock(return_value=(job, pf, insp, None)),
                ),
            ):
                with self.assertRaises(HTTPException) as ctx_diff_prof:
                    await main_module.upload_construction_image(
                        project_id=str(project_a.id),
                        notes="Gate A",
                        prompt_profile="structural",
                        idempotency_header="same-key",
                        file=_make_upload(raw1),
                        db=MagicMock(),
                        current_user=user,
                    )
            self.assertEqual(ctx_diff_prof.exception.status_code, 409)

            # 4) Concurrent IntegrityError race: pre-check returned None, commit hit exact 23505
            #    uq_inference_jobs_project_id_idempotency_key, loser removes ONLY its own file
            #    and returns winning replay!
            idempotency_orig = SimpleNamespace(
                sqlstate="23505",
                diag=SimpleNamespace(constraint_name=main_module.IDEMPOTENCY_CONSTRAINT_NAME),
            )
            db_race, _ = _mock_db_with_flush()
            db_race.commit = AsyncMock(
                side_effect=IntegrityError("INSERT", {}, idempotency_orig)
            )
            with (
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project_a)),
                patch.object(
                    main_module,
                    "get_upload_bundle_by_idempotency_key",
                    AsyncMock(side_effect=[None, (job, pf, insp, None)]),
                ),
            ):
                race_resp = await main_module.upload_construction_image(
                    project_id=str(project_a.id),
                    notes="Gate A",
                    prompt_profile="general",
                    idempotency_header="same-key",
                    file=_make_upload(raw1),
                    db=db_race,
                    current_user=user,
                )
            self.assertEqual(race_resp.job_id, job.id)
            self.assertTrue(race_resp.idempotent_replay)
            # Only winner's stored_file exists; loser's file was cleaned up!
            self.assertEqual([p.name for p in uploads_dir.iterdir()], [stored_file.name])

            # 4b) Concurrent 23505 race with MISMATCHED params -> 409 Conflict, winner file preserved
            db_race_conflict, _ = _mock_db_with_flush()
            db_race_conflict.commit = AsyncMock(
                side_effect=IntegrityError("INSERT", {}, idempotency_orig)
            )
            with (
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project_a)),
                patch.object(
                    main_module,
                    "get_upload_bundle_by_idempotency_key",
                    AsyncMock(side_effect=[None, (job, pf, insp, None)]),
                ),
            ):
                with self.assertRaises(HTTPException) as ctx_race_conflict:
                    await main_module.upload_construction_image(
                        project_id=str(project_a.id),
                        notes="Gate A",
                        prompt_profile="structural",
                        idempotency_header="same-key",
                        file=_make_upload(raw1),
                        db=db_race_conflict,
                        current_user=user,
                    )
            self.assertEqual(ctx_race_conflict.exception.status_code, 409)
            self.assertEqual([p.name for p in uploads_dir.iterdir()], [stored_file.name])

            # 5) Cross-project isolation: same key in Project B does NOT return Project A's job
            db_proj_b, added_b = _mock_db_with_flush()
            with (
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project_b)),
                patch.object(main_module, "get_upload_bundle_by_idempotency_key", AsyncMock(return_value=None)),
            ):
                resp_b = await main_module.upload_construction_image(
                    project_id=str(project_b.id),
                    idempotency_header="same-key",
                    file=_make_upload(raw1),
                    db=db_proj_b,
                    current_user=user,
                )
            self.assertEqual(resp_b.project_id, project_b.id)
            self.assertNotEqual(resp_b.job_id, job.id)
            self.assertFalse(resp_b.idempotent_replay)
            self.assertEqual(len([x for x in added_b if isinstance(x, InferenceJob)]), 1)

    async def test_default_admission_controller_allows_four_concurrent_and_rejects_fifth(self):
        self.assertEqual(main_module.MAX_CONCURRENT_UPLOADS, 4)
        admission = main_module.UploadAdmissionController(max_concurrent=4)

        started_count = 0
        all_four_entered = threading.Event()
        allow_finish = threading.Event()
        counter_lock = threading.Lock()
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        raw = _encode_image("PNG", (16, 16))

        def slow_validate(image_bytes, content_type):
            nonlocal started_count
            with counter_lock:
                started_count += 1
                if started_count == 4:
                    all_four_entered.set()
            allow_finish.wait(timeout=5)
            return ("PNG", 16, 16, None, None)

        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "storage" / "uploads"
            uploads_dir.mkdir(parents=True)

            async def one_upload():
                db, _ = _mock_db_with_flush()
                return await main_module.upload_construction_image(
                    project_id=str(project.id),
                    file=_make_upload(raw),
                    db=db,
                    current_user=user,
                )

            with (
                patch.object(main_module, "upload_admission", admission),
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "validate_and_decode_image", side_effect=slow_validate),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
            ):
                tasks = [asyncio.create_task(one_upload()) for _ in range(4)]
                self.assertTrue(await asyncio.to_thread(all_four_entered.wait, 5))
                self.assertEqual(admission.in_flight, 4)

                # Fifth request must be rejected with 429
                with self.assertRaises(HTTPException) as ctx_fifth:
                    await one_upload()
                self.assertEqual(ctx_fifth.exception.status_code, 429)

                allow_finish.set()
                results = await asyncio.gather(*tasks)
                self.assertEqual(len(results), 4)
                self.assertTrue(all(r.job_status == InferenceJobStatus.QUEUED for r in results))
                self.assertEqual(admission.in_flight, 0)

    async def test_idempotency_zone_notes_header_validation_and_unrelated_integrity_error(self):
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        zone_1 = SimpleNamespace(id=uuid4(), name="Zone 1")
        zone_2 = SimpleNamespace(id=uuid4(), name="Zone 2")
        raw = _encode_image("PNG", (20, 20), color="green")

        # Validation errors for malformed idempotency keys -> 422
        with patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)):
            for label, kwargs in (
                ("blank header", {"idempotency_header": "   "}),
                ("blank form key", {"idempotency_key": "   "}),
                ("oversized key", {"idempotency_header": "k" * 129}),
                ("conflicting header & form", {"idempotency_header": "k1", "idempotency_key": "k2"}),
            ):
                with self.subTest(case=label):
                    with self.assertRaises(HTTPException) as ctx:
                        await main_module.upload_construction_image(
                            project_id=str(project.id),
                            file=_make_upload(raw),
                            db=MagicMock(),
                            current_user=user,
                            **kwargs,
                        )
                    self.assertEqual(ctx.exception.status_code, 422)

        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "storage" / "uploads"
            uploads_dir.mkdir(parents=True)
            stored_file = uploads_dir / f"{uuid4()}.png"
            stored_file.write_bytes(raw)

            pf = ProjectFile(
                id=uuid4(),
                project_id=project.id,
                uploaded_by=user.id,
                original_filename="site.png",
                stored_filename=stored_file.name,
                file_type=main_module.ProjectFileType.SITE_IMAGE,
                file_format="png",
                mime_type="image/png",
                storage_path=str(stored_file),
                file_size=len(raw),
            )
            insp = Inspection(id=uuid4(), project_id=project.id, image_id=pf.id, zone_id=zone_1.id, notes="Note A")
            job = InferenceJob(
                id=uuid4(),
                project_id=project.id,
                image_id=pf.id,
                status=InferenceJobStatus.QUEUED,
                prompt_profile="general",
                processing_version="pipeline_v1",
                idempotency_key="key-z",
                created_at=datetime.now(timezone.utc),
            )

            # Different zone_id -> 409 Conflict
            z2_res = MagicMock()
            z2_res.scalar_one_or_none.return_value = zone_2
            db_z = MagicMock()
            db_z.execute = AsyncMock(return_value=z2_res)
            with (
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
                patch.object(
                    main_module,
                    "get_upload_bundle_by_idempotency_key",
                    AsyncMock(return_value=(job, pf, insp, zone_1)),
                ),
            ):
                with self.assertRaises(HTTPException) as ctx_zone:
                    await main_module.upload_construction_image(
                        project_id=str(project.id),
                        zone_id=str(zone_2.id),
                        notes="Note A",
                        idempotency_header="key-z",
                        file=_make_upload(raw),
                        db=db_z,
                        current_user=user,
                    )
            self.assertEqual(ctx_zone.exception.status_code, 409)

            # Different notes -> 409 Conflict
            z1_res = MagicMock()
            z1_res.scalar_one_or_none.return_value = zone_1
            db_notes = MagicMock()
            db_notes.execute = AsyncMock(return_value=z1_res)
            with (
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
                patch.object(
                    main_module,
                    "get_upload_bundle_by_idempotency_key",
                    AsyncMock(return_value=(job, pf, insp, zone_1)),
                ),
            ):
                with self.assertRaises(HTTPException) as ctx_notes:
                    await main_module.upload_construction_image(
                        project_id=str(project.id),
                        zone_id=str(zone_1.id),
                        notes="Different note",
                        idempotency_header="key-z",
                        file=_make_upload(raw),
                        db=db_notes,
                        current_user=user,
                    )
            self.assertEqual(ctx_notes.exception.status_code, 409)

            # Unrelated IntegrityError (e.g., 23503 FK error or other 23505 constraint or unattributed orig)
            # MUST NOT trigger idempotency replay/conflict lookup even if resolved_idempotency_key is set!
            unrelated_errors = [
                ("foreign_key_23503", SimpleNamespace(sqlstate="23503", diag=SimpleNamespace(constraint_name="fk_other"))),
                ("other_unique_23505", SimpleNamespace(sqlstate="23505", diag=SimpleNamespace(constraint_name="uq_other_constraint"))),
                ("unattributed_error", RuntimeError("opaque integrity error")),
            ]
            for label, orig_err in unrelated_errors:
                with self.subTest(integrity_case=label):
                    db_err, _ = _mock_db_with_flush()
                    db_err.commit = AsyncMock(side_effect=IntegrityError("INSERT", {}, orig_err))
                    bundle_mock = AsyncMock(side_effect=[None, (job, pf, insp, None)])
                    with (
                        patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                        patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
                        patch.object(main_module, "get_upload_bundle_by_idempotency_key", bundle_mock),
                        self.assertLogs(main_module.logger.name, level="ERROR"),
                    ):
                        with self.assertRaises(HTTPException) as ctx_err:
                            await main_module.upload_construction_image(
                                project_id=str(project.id),
                                idempotency_header="key-z",
                                file=_make_upload(raw),
                                db=db_err,
                                current_user=user,
                            )
                    self.assertEqual(ctx_err.exception.status_code, 500)
                    # Pre-check called once; post-IntegrityError replay lookup MUST NOT be called!
                    self.assertEqual(bundle_mock.await_count, 1)
                    db_err.rollback.assert_awaited_once()
                    # Existing file preserved; failed request's temp file cleaned up
                    self.assertEqual([p.name for p in uploads_dir.iterdir()], [stored_file.name])

    async def test_admission_slots_release_after_decode_validation_and_unexpected_errors(self):
        admission = main_module.UploadAdmissionController(max_concurrent=4)
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        raw_png = _encode_image("PNG", (30, 30))

        # 1) Invalid image bytes -> 400, slot released
        with (
            patch.object(main_module, "upload_admission", admission),
            patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
        ):
            with self.assertRaises(HTTPException) as ctx_bad:
                await main_module.upload_construction_image(
                    project_id=str(project.id),
                    file=_make_upload(b"corrupt", content_type="image/png"),
                    db=MagicMock(),
                    current_user=user,
                )
        self.assertEqual(ctx_bad.exception.status_code, 400)
        self.assertEqual(admission.in_flight, 0)

        # 2) Unsupported format / MIME mismatch -> 415, slot released
        with (
            patch.object(main_module, "upload_admission", admission),
            patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
        ):
            with self.assertRaises(HTTPException) as ctx_mime:
                await main_module.upload_construction_image(
                    project_id=str(project.id),
                    file=_make_upload(raw_png, content_type="image/jpeg"),
                    db=MagicMock(),
                    current_user=user,
                )
        self.assertEqual(ctx_mime.exception.status_code, 415)
        self.assertEqual(admission.in_flight, 0)

        # 3) Image exceeding pixel/dimension limits -> 413, slot released
        with (
            patch.object(main_module, "upload_admission", admission),
            patch.object(main_module, "MAX_IMAGE_WIDTH", 10),
            patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
        ):
            with self.assertRaises(HTTPException) as ctx_dim:
                await main_module.upload_construction_image(
                    project_id=str(project.id),
                    file=_make_upload(raw_png, content_type="image/png"),
                    db=MagicMock(),
                    current_user=user,
                )
        self.assertEqual(ctx_dim.exception.status_code, 413)
        self.assertEqual(admission.in_flight, 0)

        # 4) Unexpected exception inside decode thread -> 500 or propagated RuntimeError, slot still released
        def unexpected_decode_crash(image_bytes, content_type):
            raise RuntimeError("unexpected decoder failure")

        with (
            patch.object(main_module, "upload_admission", admission),
            patch.object(main_module, "validate_and_decode_image", side_effect=unexpected_decode_crash),
            patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
        ):
            with self.assertRaises(RuntimeError):
                await main_module.upload_construction_image(
                    project_id=str(project.id),
                    file=_make_upload(raw_png, content_type="image/png"),
                    db=MagicMock(),
                    current_user=user,
                )
        self.assertEqual(admission.in_flight, 0)


class TestInferenceJobQueryHelpers(unittest.IsolatedAsyncioTestCase):
    async def test_get_project_inference_job_compiles_project_scoped_join(self):
        project_id = uuid4()
        job_id = uuid4()
        captured = []

        res = MagicMock()
        res.one_or_none.return_value = None

        async def fake_execute(stmt):
            captured.append(stmt)
            return res

        db = MagicMock()
        db.execute = AsyncMock(side_effect=fake_execute)

        self.assertIsNone(await job_service.get_project_inference_job(db, project_id, job_id))
        sql = str(captured[0].compile(dialect=postgresql.dialect()))
        self.assertIn("JOIN project_files ON project_files.id = inference_jobs.image_id", sql)
        self.assertIn("inference_jobs.id =", sql)
        self.assertIn("inference_jobs.project_id =", sql)
        self.assertIn("project_files.project_id =", sql)

    async def test_get_upload_bundle_by_idempotency_key_compiles_project_scoped_query(self):
        project_id = uuid4()
        captured = []

        res = MagicMock()
        res.one_or_none.return_value = None

        async def fake_execute(stmt):
            captured.append(stmt)
            return res

        db = MagicMock()
        db.execute = AsyncMock(side_effect=fake_execute)

        self.assertIsNone(
            await job_service.get_upload_bundle_by_idempotency_key(
                db, project_id=project_id, idempotency_key="req-1"
            )
        )
        sql = str(captured[0].compile(dialect=postgresql.dialect()))
        self.assertIn("JOIN project_files ON project_files.id = inference_jobs.image_id", sql)
        self.assertIn("JOIN inspections ON inspections.image_id = project_files.id", sql)
        self.assertIn("LEFT OUTER JOIN construction_zones ON construction_zones.id = inspections.zone_id", sql)
        self.assertIn("inference_jobs.project_id =", sql)
        self.assertIn("inference_jobs.idempotency_key =", sql)
        self.assertIn("project_files.project_id =", sql)
        self.assertIn("inspections.project_id =", sql)


class TestJobStatusEndpoint(unittest.IsolatedAsyncioTestCase):
    async def test_job_status_states_artifacts_and_security(self):
        project_id = uuid4()
        user = SimpleNamespace(id=uuid4())
        now = datetime.now(timezone.utc)

        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            uploads_dir = fake_root / "storage" / "uploads"
            processed_dir = fake_root / "storage" / "processed"
            stem = str(uuid4())
            img_path = uploads_dir / f"{stem}.jpg"
            proc_img_dir = processed_dir / stem
            uploads_dir.mkdir(parents=True)
            proc_img_dir.mkdir(parents=True)
            img_path.write_bytes(b"orig")
            (proc_img_dir / "annotated_image.jpg").write_bytes(b"ann")
            (proc_img_dir / "segmented_overlay.jpg").write_bytes(b"ovl")
            (proc_img_dir / "results.json").write_text("{}", encoding="utf-8")

            fake_projects_py = fake_root / "backend" / "api" / "routes" / "projects.py"
            fake_projects_py.parent.mkdir(parents=True)

            image_file = ProjectFile(
                id=uuid4(),
                project_id=project_id,
                uploaded_by=user.id,
                original_filename="site.jpg",
                stored_filename=img_path.name,
                file_type=main_module.ProjectFileType.SITE_IMAGE,
                file_format="jpeg",
                mime_type="image/jpeg",
                storage_path=str(img_path),
                file_size=4,
            )

            with (
                patch.object(projects_routes, "__file__", str(fake_projects_py)),
                patch.object(projects_routes, "get_project_by_id", AsyncMock(return_value=SimpleNamespace(id=project_id))),
            ):
                for job_status, err_code, expect_artifacts in (
                    (InferenceJobStatus.QUEUED, None, False),
                    (InferenceJobStatus.PROCESSING, None, False),
                    (InferenceJobStatus.FAILED, "PIPELINE_EXECUTION_ERROR", False),
                    (InferenceJobStatus.SUCCEEDED, None, True),
                ):
                    with self.subTest(status=job_status):
                        job = InferenceJob(
                            id=uuid4(),
                            project_id=project_id,
                            image_id=image_file.id,
                            status=job_status,
                            prompt_profile="structural",
                            processing_version="pipeline_v1",
                            attempts=1 if job_status != InferenceJobStatus.QUEUED else 0,
                            max_attempts=3,
                            worker_id="secret-worker-host-1",
                            idempotency_key="secret-idemp-key",
                            error_code=err_code,
                            created_at=now,
                            started_at=now if job_status != InferenceJobStatus.QUEUED else None,
                            completed_at=now if job_status in (InferenceJobStatus.SUCCEEDED, InferenceJobStatus.FAILED) else None,
                        )
                        with patch.object(
                            projects_routes,
                            "get_project_inference_job",
                            AsyncMock(return_value=(job, image_file)),
                        ):
                            resp = await projects_routes.get_project_job_status_endpoint(
                                project_id=project_id,
                                job_id=job.id,
                                db=AsyncMock(),
                                current_user=user,
                            )

                        dumped = resp.model_dump(mode="json")
                        self.assertEqual(dumped["status"], job_status.value)
                        self.assertEqual(dumped["error_code"], err_code)
                        # Sensitive internal fields must NEVER appear
                        self.assertNotIn("worker_id", dumped)
                        self.assertNotIn("lease_expires_at", dumped)
                        self.assertNotIn("heartbeat_at", dumped)
                        self.assertNotIn("idempotency_key", dumped)
                        self.assertNotIn("secret-worker", str(dumped))
                        self.assertNotIn("storage", str(dumped))

                        if expect_artifacts:
                            self.assertIsNotNone(resp.artifacts)
                            self.assertTrue(resp.artifacts.original_url.endswith("/file"))
                            self.assertTrue(resp.artifacts.annotated_url.endswith("/annotated"))
                            self.assertTrue(resp.artifacts.overlay_url.endswith("/overlay"))
                            self.assertTrue(resp.artifacts.analysis_url.endswith("/analysis"))
                        else:
                            self.assertIsNone(resp.artifacts)

                # Job not in requested project -> 404
                with patch.object(projects_routes, "get_project_inference_job", AsyncMock(return_value=None)):
                    with self.assertRaises(HTTPException) as ctx_not_found:
                        await projects_routes.get_project_job_status_endpoint(
                            project_id=project_id,
                            job_id=uuid4(),
                            db=AsyncMock(),
                            current_user=user,
                        )
                self.assertEqual(ctx_not_found.exception.status_code, 404)

            # Unauthorized project access -> 404
            with patch.object(projects_routes, "get_project_by_id", AsyncMock(return_value=None)):
                with self.assertRaises(HTTPException) as ctx_unauth:
                    await projects_routes.get_project_job_status_endpoint(
                        project_id=project_id,
                        job_id=uuid4(),
                        db=AsyncMock(),
                        current_user=user,
                    )
            self.assertEqual(ctx_unauth.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
