from datetime import date, datetime, timezone
from decimal import Decimal
import os
import unittest
from uuid import uuid4

from backend.models.progress import (
    ElementOperationalStatus,
    ElementProgress,
    EvidenceOutcome,
    ProgressBaseline,
    ProgressBaselineStatus,
    ProgressEvidence,
    ProgressEvidenceReview,
    ProgressSnapshot,
    ProgressUnit,
    QuantitySource,
    ReviewDecision,
    VerificationMethod,
    WorkPackage,
    WorkPackageElement,
)


class TestProgressModelMetadata(unittest.TestCase):
    def test_tables_enums_and_constraints_registered(self):
        self.assertEqual(ProgressBaseline.__tablename__, "progress_baselines")
        self.assertEqual(WorkPackage.__tablename__, "work_packages")
        self.assertEqual(WorkPackageElement.__tablename__, "work_package_elements")
        self.assertEqual(ElementProgress.__tablename__, "element_progress")
        self.assertEqual(ProgressEvidence.__tablename__, "progress_evidence")
        self.assertEqual(ProgressEvidenceReview.__tablename__, "progress_evidence_reviews")
        self.assertEqual(ProgressSnapshot.__tablename__, "progress_snapshots")

        self.assertEqual({m.value for m in ProgressUnit}, {"m3", "m2", "m", "count"})
        self.assertEqual(
            {m.value for m in EvidenceOutcome},
            {"unobserved", "insufficient_evidence", "blocked", "verified_zero", "verified_partial", "verified_complete"},
        )
        self.assertEqual({m.value for m in ReviewDecision}, {"accepted", "rejected", "superseded"})

        baseline_idx = {i.name for i in ProgressBaseline.__table__.indexes}
        self.assertIn("uq_progress_baselines_active_approved", baseline_idx)
        baseline_cons = {c.name for c in ProgressBaseline.__table__.constraints}
        self.assertIn("uq_progress_baselines_id_project", baseline_cons)
        wp_cons = {c.name for c in WorkPackage.__table__.constraints}
        self.assertIn("uq_work_packages_id_baseline", wp_cons)
        ep_cons = {c.name for c in ElementProgress.__table__.constraints}
        self.assertIn("fk_element_progress_last_accepted_same_wpe", ep_cons)
        self.assertIn("fk_element_progress_last_measurement_same_wpe", ep_cons)
        snap_cons = {c.name for c in ProgressSnapshot.__table__.constraints}
        self.assertIn("fk_progress_snapshots_baseline_project", snap_cons)
        self.assertIn("fk_progress_snapshots_package_baseline", snap_cons)
        ev_cons = {c.name for c in ProgressEvidence.__table__.constraints}
        self.assertIn("fk_progress_evidence_supersedes_same_wpe", ev_cons)
        self.assertIn("ck_progress_evidence_no_self_supersede", ev_cons)
        self.assertIn("ck_progress_evidence_verified_zero_fraction", ev_cons)
        self.assertIn("ck_progress_evidence_verified_complete_fraction", ev_cons)
        self.assertIn("ck_progress_evidence_verified_partial_fraction", ev_cons)
        self.assertIn("ck_progress_evidence_non_measurement_null_fraction", ev_cons)


@unittest.skipUnless(
    os.getenv("TEST_DATABASE_URL"),
    "Requires dedicated TEST_DATABASE_URL pointing to sitesyncai_concurrency_test.",
)
class TestProgressPostgreSQLIntegration(unittest.IsolatedAsyncioTestCase):
    async def _create_verified_engine(self):
        from sqlalchemy import text
        from sqlalchemy.engine import make_url
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool

        url = make_url(os.environ["TEST_DATABASE_URL"].strip())
        if url.get_backend_name() != "postgresql":
            self.fail("TEST_DATABASE_URL must be PostgreSQL.")
        if (url.database or "").strip().lower() != "sitesyncai_concurrency_test":
            self.fail("TEST_DATABASE_URL must target sitesyncai_concurrency_test.")

        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.connect() as conn:
                db_name = (await conn.execute(text("SELECT current_database()"))).scalar_one()
                if str(db_name).strip().lower() != "sitesyncai_concurrency_test":
                    self.fail(f"Refusing to run against database {db_name!r}.")
        except BaseException:
            await engine.dispose()
            raise
        return engine, async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def test_composite_fks_checks_immutability_and_deletion_policies(self):
        from sqlalchemy import delete, text, update
        from sqlalchemy.exc import DBAPIError, IntegrityError

        from backend.models.bim import BIMElement, BIMModel, BIMModelVersion
        from backend.models.construction_zone import ConstructionZone
        from backend.models.project import Project
        from backend.models.project_file import ProjectFile, ProjectFileType
        from backend.models.user import User

        engine = None
        try:
            engine, sf = await self._create_verified_engine()
            tag = uuid4().hex[:10]
            now = datetime.now(timezone.utc)
            user_id = uuid4()
            proj_a_id, proj_b_id = uuid4(), uuid4()
            zone_id = uuid4()
            file_a_id, file_b_id = uuid4(), uuid4()
            model_a_id, model_b_id = uuid4(), uuid4()
            ver_a1_id, ver_a2_id = uuid4(), uuid4()
            el_a1_id, el_a2_id = uuid4(), uuid4()
            base_id, wp_m_id, wp_m2_id, wpe_1_id, wpe_2_id = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
            ev_1_id = uuid4()
            rev_1_id = uuid4()

            async with sf() as s:
                tables = set(
                    (await s.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))).scalars().all()
                )
                for tbl in (
                    "progress_baselines",
                    "work_packages",
                    "work_package_elements",
                    "element_progress",
                    "progress_evidence",
                    "progress_evidence_reviews",
                    "progress_snapshots",
                ):
                    self.assertIn(tbl, tables)

                s.add(User(id=user_id, google_id=f"pg-{tag}", email=f"pg-{tag}@example.test", full_name="PG Test", is_active=True, email_verified=True))
                await s.flush()
                s.add_all([
                    Project(id=proj_a_id, project_name=f"PA-{tag}", owner_id=user_id),
                    Project(id=proj_b_id, project_name=f"PB-{tag}", owner_id=user_id),
                ])
                await s.flush()
                s.add_all([
                    ConstructionZone(id=zone_id, project_id=proj_a_id, name="Zone 1"),
                    ProjectFile(id=file_a_id, project_id=proj_a_id, uploaded_by=user_id, original_filename="a.ifc", stored_filename=f"{file_a_id}.ifc", file_type=ProjectFileType.BIM, file_format="ifc", mime_type="application/x-step", storage_path=f"/nonexistent/{file_a_id}.ifc", file_size=10),
                    ProjectFile(id=file_b_id, project_id=proj_b_id, uploaded_by=user_id, original_filename="b.ifc", stored_filename=f"{file_b_id}.ifc", file_type=ProjectFileType.BIM, file_format="ifc", mime_type="application/x-step", storage_path=f"/nonexistent/{file_b_id}.ifc", file_size=10),
                    BIMModel(id=model_a_id, project_id=proj_a_id, name="MA", created_by=user_id),
                    BIMModel(id=model_b_id, project_id=proj_b_id, name="MB", created_by=user_id),
                ])
                await s.flush()
                s.add_all([
                    BIMModelVersion(id=ver_a1_id, bim_model_id=model_a_id, project_file_id=file_a_id, version_number=1, sha256="a" * 64, is_active=True),
                    BIMModelVersion(id=ver_a2_id, bim_model_id=model_a_id, project_file_id=file_a_id, version_number=2, sha256="b" * 64, is_active=False),
                ])
                await s.flush()
                s.add_all([
                    BIMElement(id=el_a1_id, bim_model_version_id=ver_a1_id, global_id=f"G1-{tag}", ifc_class="IfcWall"),
                    BIMElement(id=el_a2_id, bim_model_version_id=ver_a2_id, global_id=f"G2-{tag}", ifc_class="IfcWall"),
                ])
                await s.flush()
                s.add(ProgressBaseline(
                    id=base_id,
                    project_id=proj_a_id,
                    bim_model_id=model_a_id,
                    bim_model_version_id=ver_a1_id,
                    baseline_scope="structural",
                    revision_number=1,
                    name="Rev 1",
                    status=ProgressBaselineStatus.APPROVED,
                    created_by=user_id,
                    approved_by=user_id,
                    approved_at=now,
                ))
                await s.flush()
                s.add_all([
                    WorkPackage(id=wp_m_id, baseline_id=base_id, project_id=proj_a_id, bim_model_version_id=ver_a1_id, zone_id=zone_id, code="WALL_LEN", name="Wall Length", unit=ProgressUnit.M, weight=Decimal("60.0000")),
                    WorkPackage(id=wp_m2_id, baseline_id=base_id, project_id=proj_a_id, bim_model_version_id=ver_a1_id, code="WALL_AREA", name="Wall Area", unit=ProgressUnit.M2, weight=Decimal("40.0000")),
                ])
                await s.flush()
                # Verified real IFC conversion example: 6000 mm * 0.001 = 6 m, 21.154416 m2 * 1.0 = 21.154416 m2.
                s.add_all([
                    WorkPackageElement(
                        id=wpe_1_id,
                        work_package_id=wp_m_id,
                        bim_model_version_id=ver_a1_id,
                        bim_element_id=el_a1_id,
                        source_quantity=Decimal("6000.000000"),
                        source_unit="mm",
                        conversion_factor=Decimal("0.001000000"),
                        baseline_quantity=Decimal("6.000000"),
                        unit=ProgressUnit.M,
                        quantity_source=QuantitySource.QTO_LENGTH,
                        source_property_name="Qto_WallBaseQuantities.Length",
                    ),
                    WorkPackageElement(
                        id=wpe_2_id,
                        work_package_id=wp_m2_id,
                        bim_model_version_id=ver_a1_id,
                        bim_element_id=el_a1_id,
                        source_quantity=Decimal("21.154416"),
                        source_unit="m2",
                        conversion_factor=Decimal("1.000000000"),
                        baseline_quantity=Decimal("21.154416"),
                        unit=ProgressUnit.M2,
                        quantity_source=QuantitySource.QTO_NET_SIDE_AREA,
                        source_property_name="Qto_WallBaseQuantities.NetSideArea",
                    ),
                ])
                await s.flush()
                s.add(ProgressEvidence(
                    id=ev_1_id,
                    work_package_element_id=wpe_1_id,
                    observed_status=EvidenceOutcome.VERIFIED_PARTIAL,
                    observed_fraction=Decimal("0.70000"),
                    dedupe_key=f"dk-{tag}",
                    recorded_by=user_id,
                    observed_at=now,
                ))
                await s.flush()
                s.add(ProgressEvidenceReview(
                    id=rev_1_id,
                    evidence_id=ev_1_id,
                    review_seq=1,
                    decision=ReviewDecision.ACCEPTED,
                    verification_method=VerificationMethod.MANUAL_FIELD,
                    reviewed_by=user_id,
                    reviewed_at=now,
                ))
                s.add(ElementProgress(
                    id=uuid4(),
                    work_package_element_id=wpe_1_id,
                    operational_status=ElementOperationalStatus.IN_PROGRESS,
                    last_verified_completion_fraction=Decimal("0.70000"),
                    last_verified_completed_quantity=Decimal("4.200000"),
                    last_accepted_evidence_id=ev_1_id,
                    last_measurement_evidence_id=ev_1_id,
                ))
                s.add(ProgressSnapshot(
                    id=uuid4(),
                    project_id=proj_a_id,
                    baseline_id=base_id,
                    snapshot_date=date(2026, 12, 24),
                    actual_pct=Decimal("42.0000"),
                    coverage_pct=Decimal("60.0000"),
                ))
                await s.commit()

            # 1. Cross-project model mismatch rejected on progress_baselines
            async with sf() as s:
                s.add(ProgressBaseline(
                    id=uuid4(),
                    project_id=proj_b_id,
                    bim_model_id=model_a_id,
                    bim_model_version_id=ver_a1_id,
                    baseline_scope="structural",
                    revision_number=2,
                    name="Bad Project",
                ))
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # 2. Unit mismatch rejected by composite FK on work_package_elements
            async with sf() as s:
                s.add(WorkPackageElement(
                    id=uuid4(),
                    work_package_id=wp_m_id,
                    bim_model_version_id=ver_a1_id,
                    bim_element_id=el_a1_id,
                    unit=ProgressUnit.M3,
                    quantity_source=QuantitySource.MISSING,
                ))
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # 3. Cross-version bim_element_id rejected by composite FK
            async with sf() as s:
                s.add(WorkPackageElement(
                    id=uuid4(),
                    work_package_id=wp_m_id,
                    bim_model_version_id=ver_a1_id,
                    bim_element_id=el_a2_id,
                    unit=ProgressUnit.M,
                    quantity_source=QuantitySource.MISSING,
                ))
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # 4. Duplicate dedupe_key rejected
            async with sf() as s:
                s.add(ProgressEvidence(
                    id=uuid4(),
                    work_package_element_id=wpe_1_id,
                    observed_status=EvidenceOutcome.VERIFIED_ZERO,
                    observed_fraction=Decimal("0.00000"),
                    dedupe_key=f"dk-{tag}",
                    observed_at=now,
                ))
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # 5. Self-supersession rejected
            self_id = uuid4()
            async with sf() as s:
                s.add(ProgressEvidence(
                    id=self_id,
                    work_package_element_id=wpe_1_id,
                    observed_status=EvidenceOutcome.BLOCKED,
                    supersedes_evidence_id=self_id,
                    observed_at=now,
                ))
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # 6. Cross-WPE supersession rejected
            async with sf() as s:
                s.add(ProgressEvidence(
                    id=uuid4(),
                    work_package_element_id=wpe_2_id,
                    observed_status=EvidenceOutcome.BLOCKED,
                    supersedes_evidence_id=ev_1_id,
                    observed_at=now,
                ))
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # 7. verified_zero requires fraction = 0; blocked requires NULL
            async with sf() as s:
                s.add(ProgressEvidence(
                    id=uuid4(),
                    work_package_element_id=wpe_1_id,
                    observed_status=EvidenceOutcome.VERIFIED_ZERO,
                    observed_fraction=Decimal("0.50000"),
                    observed_at=now,
                ))
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # 8. Immutability trigger rejects UPDATE and DELETE on evidence & reviews
            for stmt in (
                update(ProgressEvidence).where(ProgressEvidence.id == ev_1_id).values(notes="tamper"),
                delete(ProgressEvidence).where(ProgressEvidence.id == ev_1_id),
                update(ProgressEvidenceReview).where(ProgressEvidenceReview.id == rev_1_id).values(reason="tamper"),
                delete(ProgressEvidenceReview).where(ProgressEvidenceReview.id == rev_1_id),
            ):
                async with sf() as s:
                    with self.assertRaises(DBAPIError):
                        await s.execute(stmt)
                        await s.commit()
                    await s.rollback()

            # 9. Duplicate review_seq rejected
            async with sf() as s:
                s.add(ProgressEvidenceReview(
                    id=uuid4(),
                    evidence_id=ev_1_id,
                    review_seq=1,
                    decision=ReviewDecision.REJECTED,
                    verification_method=VerificationMethod.MANUAL_FIELD,
                    reviewed_at=now,
                ))
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # 10. Deleting construction_zone sets work_packages.zone_id to NULL
            async with sf() as s:
                await s.execute(delete(ConstructionZone).where(ConstructionZone.id == zone_id))
                await s.commit()
                wp_after = await s.get(WorkPackage, wp_m_id)
                self.assertIsNone(wp_after.zone_id)

            # 11. RESTRICT prevents deleting referenced work_package_element
            async with sf() as s:
                with self.assertRaises(IntegrityError):
                    await s.execute(delete(WorkPackageElement).where(WorkPackageElement.id == wpe_1_id))
                    await s.commit()
                await s.rollback()
        finally:
            if engine is not None:
                await engine.dispose()

    async def test_hardened_composite_fks_deletions_and_checks(self):
        from sqlalchemy import delete, select
        from sqlalchemy.exc import DBAPIError, IntegrityError

        from backend.models.bim import BIMElement, BIMModel, BIMModelVersion
        from backend.models.construction_zone import ConstructionZone
        from backend.models.inference_job import InferenceJob, InferenceJobStatus
        from backend.models.inspection import Inspection
        from backend.models.project import Project
        from backend.models.project_file import ProjectFile, ProjectFileType
        from backend.models.user import User

        engine = None
        try:
            engine, sf = await self._create_verified_engine()
            tag = uuid4().hex[:10]
            now = datetime.now(timezone.utc)
            snap_day = date(2026, 12, 24)

            user_id = uuid4()
            other_user_id = uuid4()
            proj_a_id, proj_b_id = uuid4(), uuid4()
            zone_id = uuid4()
            bim_file_a_id, bim_file_b_id = uuid4(), uuid4()
            img_file_id = uuid4()
            insp_id = uuid4()
            job_id = uuid4()
            model_a_id, model_b_id = uuid4(), uuid4()
            ver_a_id, ver_b_id = uuid4(), uuid4()
            el_a1_id, el_a2_id, el_a3_id, el_b1_id = uuid4(), uuid4(), uuid4(), uuid4()
            base_a1_id, base_a2_id, base_b1_id = uuid4(), uuid4(), uuid4()
            wp_m_id, wp_m2_id, wp_m3_id, wp_cnt_id, wp_a2_id = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
            wpe_m_id, wpe_m2_id, wpe_m3_id, wpe_cnt_id, wpe_boq_id = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
            ev_m_id, ev_m2_id, ev_sup_id = uuid4(), uuid4(), uuid4()
            rev_m_id = uuid4()
            ep_m_id, ep_m2_id = uuid4(), uuid4()

            async with sf() as s:
                s.add_all([
                    User(id=user_id, google_id=f"u1-{tag}", email=f"u1-{tag}@example.test", full_name="U1", is_active=True, email_verified=True),
                    User(id=other_user_id, google_id=f"u2-{tag}", email=f"u2-{tag}@example.test", full_name="U2", is_active=True, email_verified=True),
                ])
                await s.flush()
                s.add_all([
                    Project(id=proj_a_id, project_name=f"PA2-{tag}", owner_id=user_id),
                    Project(id=proj_b_id, project_name=f"PB2-{tag}", owner_id=user_id),
                ])
                await s.flush()
                s.add_all([
                    ConstructionZone(id=zone_id, project_id=proj_a_id, name="Zone H"),
                    ProjectFile(id=bim_file_a_id, project_id=proj_a_id, uploaded_by=other_user_id, original_filename="a.ifc", stored_filename=f"{bim_file_a_id}.ifc", file_type=ProjectFileType.BIM, file_format="ifc", mime_type="application/x-step", storage_path=f"/nonexistent/{bim_file_a_id}.ifc", file_size=10),
                    ProjectFile(id=bim_file_b_id, project_id=proj_b_id, uploaded_by=other_user_id, original_filename="b.ifc", stored_filename=f"{bim_file_b_id}.ifc", file_type=ProjectFileType.BIM, file_format="ifc", mime_type="application/x-step", storage_path=f"/nonexistent/{bim_file_b_id}.ifc", file_size=10),
                    ProjectFile(id=img_file_id, project_id=proj_a_id, uploaded_by=other_user_id, original_filename="img.jpg", stored_filename=f"{img_file_id}.jpg", file_type=ProjectFileType.SITE_IMAGE, file_format="jpg", mime_type="image/jpeg", storage_path=f"/nonexistent/{img_file_id}.jpg", file_size=10),
                    BIMModel(id=model_a_id, project_id=proj_a_id, name="MA2", created_by=other_user_id),
                    BIMModel(id=model_b_id, project_id=proj_b_id, name="MB2", created_by=other_user_id),
                ])
                await s.flush()
                s.add_all([
                    Inspection(id=insp_id, project_id=proj_a_id, image_id=img_file_id, zone_id=zone_id),
                    InferenceJob(id=job_id, project_id=proj_a_id, image_id=img_file_id, status=InferenceJobStatus.SUCCEEDED),
                    BIMModelVersion(id=ver_a_id, bim_model_id=model_a_id, project_file_id=bim_file_a_id, version_number=1, sha256="c" * 64, is_active=True),
                    BIMModelVersion(id=ver_b_id, bim_model_id=model_b_id, project_file_id=bim_file_b_id, version_number=1, sha256="d" * 64, is_active=True),
                ])
                await s.flush()
                s.add_all([
                    BIMElement(id=el_a1_id, bim_model_version_id=ver_a_id, global_id=f"HA1-{tag}", ifc_class="IfcWall"),
                    BIMElement(id=el_a2_id, bim_model_version_id=ver_a_id, global_id=f"HA2-{tag}", ifc_class="IfcSlab"),
                    BIMElement(id=el_a3_id, bim_model_version_id=ver_a_id, global_id=f"HA3-{tag}", ifc_class="IfcDoor"),
                    BIMElement(id=el_b1_id, bim_model_version_id=ver_b_id, global_id=f"HB1-{tag}", ifc_class="IfcWall"),
                ])
                await s.flush()
                s.add_all([
                    ProgressBaseline(id=base_a1_id, project_id=proj_a_id, bim_model_id=model_a_id, bim_model_version_id=ver_a_id, baseline_scope="scope1", revision_number=1, name="A1", status=ProgressBaselineStatus.APPROVED, created_by=other_user_id, approved_by=other_user_id, approved_at=now),
                    ProgressBaseline(id=base_a2_id, project_id=proj_a_id, bim_model_id=model_a_id, bim_model_version_id=ver_a_id, baseline_scope="scope2", revision_number=1, name="A2", status=ProgressBaselineStatus.DRAFT, created_by=other_user_id),
                    ProgressBaseline(id=base_b1_id, project_id=proj_b_id, bim_model_id=model_b_id, bim_model_version_id=ver_b_id, baseline_scope="scope1", revision_number=1, name="B1", status=ProgressBaselineStatus.DRAFT, created_by=other_user_id),
                ])
                await s.flush()
                s.add_all([
                    WorkPackage(id=wp_m_id, baseline_id=base_a1_id, project_id=proj_a_id, bim_model_version_id=ver_a_id, zone_id=zone_id, code="WPM", name="Wall Len", unit=ProgressUnit.M, weight=Decimal("25.0000")),
                    WorkPackage(id=wp_m2_id, baseline_id=base_a1_id, project_id=proj_a_id, bim_model_version_id=ver_a_id, code="WPM2", name="Wall Area", unit=ProgressUnit.M2, weight=Decimal("25.0000")),
                    WorkPackage(id=wp_m3_id, baseline_id=base_a1_id, project_id=proj_a_id, bim_model_version_id=ver_a_id, code="WPM3", name="Slab Vol", unit=ProgressUnit.M3, weight=Decimal("25.0000")),
                    WorkPackage(id=wp_cnt_id, baseline_id=base_a1_id, project_id=proj_a_id, bim_model_version_id=ver_a_id, code="WPC", name="Doors", unit=ProgressUnit.COUNT, weight=Decimal("25.0000")),
                    WorkPackage(id=wp_a2_id, baseline_id=base_a2_id, project_id=proj_a_id, bim_model_version_id=ver_a_id, code="WPA2", name="Other Base", unit=ProgressUnit.M, weight=Decimal("100.0000")),
                ])
                await s.flush()
                # Quantity representations: m3, m2, mm->m, count, manual_boq
                s.add_all([
                    WorkPackageElement(id=wpe_m_id, work_package_id=wp_m_id, bim_model_version_id=ver_a_id, bim_element_id=el_a1_id, source_quantity=Decimal("6000.000000"), source_unit="mm", conversion_factor=Decimal("0.001000000"), baseline_quantity=Decimal("6.000000"), unit=ProgressUnit.M, quantity_source=QuantitySource.QTO_LENGTH, source_property_name="Qto_WallBaseQuantities.Length"),
                    WorkPackageElement(id=wpe_m2_id, work_package_id=wp_m2_id, bim_model_version_id=ver_a_id, bim_element_id=el_a1_id, source_quantity=Decimal("21.154416"), source_unit="m2", conversion_factor=Decimal("1.000000000"), baseline_quantity=Decimal("21.154416"), unit=ProgressUnit.M2, quantity_source=QuantitySource.QTO_NET_SIDE_AREA, source_property_name="Qto_WallBaseQuantities.NetSideArea"),
                    WorkPackageElement(id=wpe_m3_id, work_package_id=wp_m3_id, bim_model_version_id=ver_a_id, bim_element_id=el_a2_id, source_quantity=Decimal("4.230883"), source_unit="m3", conversion_factor=Decimal("1.000000000"), baseline_quantity=Decimal("4.230883"), unit=ProgressUnit.M3, quantity_source=QuantitySource.QTO_NET_VOLUME, source_property_name="Qto_SlabBaseQuantities.NetVolume"),
                    WorkPackageElement(id=wpe_cnt_id, work_package_id=wp_cnt_id, bim_model_version_id=ver_a_id, bim_element_id=el_a3_id, source_quantity=Decimal("1.000000"), source_unit="count", conversion_factor=Decimal("1.000000000"), baseline_quantity=Decimal("1.000000"), unit=ProgressUnit.COUNT, quantity_source=QuantitySource.COUNT),
                    WorkPackageElement(id=wpe_boq_id, work_package_id=wp_m3_id, bim_model_version_id=ver_a_id, bim_element_id=el_a1_id, source_quantity=Decimal("12.500000"), source_unit="m3", conversion_factor=Decimal("1.000000000"), baseline_quantity=Decimal("12.500000"), unit=ProgressUnit.M3, quantity_source=QuantitySource.MANUAL_BOQ),
                ])
                await s.flush()
                # Evidence with cv_confidence boundaries 0 and 1, plus superseding chain
                s.add_all([
                    ProgressEvidence(id=ev_m_id, work_package_element_id=wpe_m_id, inspection_id=insp_id, project_file_id=img_file_id, inference_job_id=job_id, cv_confidence=Decimal("0.0000"), observed_status=EvidenceOutcome.VERIFIED_PARTIAL, observed_fraction=Decimal("0.50000"), recorded_by=other_user_id, observed_at=now),
                    ProgressEvidence(id=ev_m2_id, work_package_element_id=wpe_m2_id, cv_confidence=Decimal("1.0000"), observed_status=EvidenceOutcome.VERIFIED_COMPLETE, observed_fraction=Decimal("1.00000"), observed_at=now),
                ])
                await s.flush()
                s.add(ProgressEvidence(id=ev_sup_id, work_package_element_id=wpe_m_id, supersedes_evidence_id=ev_m_id, observed_status=EvidenceOutcome.VERIFIED_COMPLETE, observed_fraction=Decimal("1.00000"), observed_at=now))
                await s.flush()
                s.add(ProgressEvidenceReview(id=rev_m_id, evidence_id=ev_m_id, review_seq=1, decision=ReviewDecision.ACCEPTED, verification_method=VerificationMethod.CV_ASSISTED, reviewed_by=other_user_id, reviewed_at=now))
                # ElementProgress: valid same-WPE pointers, and valid NULL pointers
                s.add_all([
                    ElementProgress(id=ep_m_id, work_package_element_id=wpe_m_id, operational_status=ElementOperationalStatus.IN_PROGRESS, last_accepted_evidence_id=ev_m_id, last_measurement_evidence_id=ev_m_id),
                    ElementProgress(id=ep_m2_id, work_package_element_id=wpe_m2_id, operational_status=ElementOperationalStatus.UNVERIFIED, last_accepted_evidence_id=None, last_measurement_evidence_id=None),
                ])
                # Snapshots: project-level and two distinct WP-level scopes coexist on same date
                s.add_all([
                    ProgressSnapshot(id=uuid4(), project_id=proj_a_id, baseline_id=base_a1_id, work_package_id=None, snapshot_date=snap_day, actual_pct=Decimal("25.0000"), coverage_pct=Decimal("50.0000"), baseline_quantity=Decimal("100.000000"), verified_quantity=Decimal("25.000000"), unverified_quantity=Decimal("50.000000")),
                    ProgressSnapshot(id=uuid4(), project_id=proj_a_id, baseline_id=base_a1_id, work_package_id=wp_m_id, snapshot_date=snap_day, actual_pct=Decimal("50.0000"), coverage_pct=Decimal("100.0000")),
                    ProgressSnapshot(id=uuid4(), project_id=proj_a_id, baseline_id=base_a1_id, work_package_id=wp_m2_id, snapshot_date=snap_day, actual_pct=Decimal("100.0000"), coverage_pct=Decimal("100.0000")),
                ])
                await s.commit()

            # A. ElementProgress composite evidence FK checks (cross-WPE rejected on both columns)
            for ep_kwargs in (
                {"id": uuid4(), "work_package_element_id": wpe_m3_id, "last_accepted_evidence_id": ev_m_id},
                {"id": uuid4(), "work_package_element_id": wpe_m3_id, "last_measurement_evidence_id": ev_m_id},
            ):
                async with sf() as s:
                    s.add(ElementProgress(**ep_kwargs))
                    with self.assertRaises(IntegrityError):
                        await s.commit()
                    await s.rollback()

            # B. ProgressSnapshot composite FKs, bounds, and uniqueness
            invalid_snapshots = [
                # cross-project baseline
                dict(project_id=proj_b_id, baseline_id=base_a1_id, work_package_id=None, snapshot_date=date(2026, 12, 25), actual_pct=Decimal("0"), coverage_pct=Decimal("0")),
                # cross-baseline work_package
                dict(project_id=proj_a_id, baseline_id=base_a1_id, work_package_id=wp_a2_id, snapshot_date=date(2026, 12, 25), actual_pct=Decimal("0"), coverage_pct=Decimal("0")),
                # invalid actual_pct
                dict(project_id=proj_a_id, baseline_id=base_a1_id, work_package_id=None, snapshot_date=date(2026, 12, 25), actual_pct=Decimal("100.01"), coverage_pct=Decimal("0")),
                dict(project_id=proj_a_id, baseline_id=base_a1_id, work_package_id=None, snapshot_date=date(2026, 12, 25), actual_pct=Decimal("-0.01"), coverage_pct=Decimal("0")),
                # invalid coverage_pct
                dict(project_id=proj_a_id, baseline_id=base_a1_id, work_package_id=None, snapshot_date=date(2026, 12, 25), actual_pct=Decimal("0"), coverage_pct=Decimal("101")),
                # negative quantities
                dict(project_id=proj_a_id, baseline_id=base_a1_id, work_package_id=None, snapshot_date=date(2026, 12, 25), actual_pct=Decimal("0"), coverage_pct=Decimal("0"), baseline_quantity=Decimal("-1")),
                dict(project_id=proj_a_id, baseline_id=base_a1_id, work_package_id=None, snapshot_date=date(2026, 12, 25), actual_pct=Decimal("0"), coverage_pct=Decimal("0"), verified_quantity=Decimal("-1")),
                dict(project_id=proj_a_id, baseline_id=base_a1_id, work_package_id=None, snapshot_date=date(2026, 12, 25), actual_pct=Decimal("0"), coverage_pct=Decimal("0"), unverified_quantity=Decimal("-1")),
                # duplicate project-level scope/date
                dict(project_id=proj_a_id, baseline_id=base_a1_id, work_package_id=None, snapshot_date=snap_day, actual_pct=Decimal("10"), coverage_pct=Decimal("10")),
                # duplicate WP-level scope/date
                dict(project_id=proj_a_id, baseline_id=base_a1_id, work_package_id=wp_m_id, snapshot_date=snap_day, actual_pct=Decimal("10"), coverage_pct=Decimal("10")),
            ]
            for kwargs in invalid_snapshots:
                async with sf() as s:
                    s.add(ProgressSnapshot(id=uuid4(), **kwargs))
                    with self.assertRaises(IntegrityError):
                        await s.commit()
                    await s.rollback()

            # C. Quantity & CHECK constraint tests
            invalid_wpes = [
                # missing with non-null source_quantity
                dict(work_package_id=wp_cnt_id, bim_model_version_id=ver_a_id, bim_element_id=el_a1_id, unit=ProgressUnit.COUNT, quantity_source=QuantitySource.MISSING, source_quantity=Decimal("1")),
                # missing with non-null baseline_quantity
                dict(work_package_id=wp_cnt_id, bim_model_version_id=ver_a_id, bim_element_id=el_a1_id, unit=ProgressUnit.COUNT, quantity_source=QuantitySource.MISSING, baseline_quantity=Decimal("1")),
                # non-missing with null baseline_quantity
                dict(work_package_id=wp_cnt_id, bim_model_version_id=ver_a_id, bim_element_id=el_a1_id, unit=ProgressUnit.COUNT, quantity_source=QuantitySource.COUNT, baseline_quantity=None),
                # negative baseline_quantity
                dict(work_package_id=wp_cnt_id, bim_model_version_id=ver_a_id, bim_element_id=el_a1_id, unit=ProgressUnit.COUNT, quantity_source=QuantitySource.COUNT, baseline_quantity=Decimal("-1")),
                # conversion_factor <= 0
                dict(work_package_id=wp_cnt_id, bim_model_version_id=ver_a_id, bim_element_id=el_a1_id, unit=ProgressUnit.COUNT, quantity_source=QuantitySource.COUNT, baseline_quantity=Decimal("1"), conversion_factor=Decimal("0")),
                dict(work_package_id=wp_cnt_id, bim_model_version_id=ver_a_id, bim_element_id=el_a1_id, unit=ProgressUnit.COUNT, quantity_source=QuantitySource.COUNT, baseline_quantity=Decimal("1"), conversion_factor=Decimal("-1")),
            ]
            for kwargs in invalid_wpes:
                async with sf() as s:
                    s.add(WorkPackageElement(id=uuid4(), **kwargs))
                    with self.assertRaises(IntegrityError):
                        await s.commit()
                    await s.rollback()

            for bad_conf in (Decimal("-0.0100"), Decimal("1.0100")):
                async with sf() as s:
                    s.add(ProgressEvidence(id=uuid4(), work_package_element_id=wpe_m_id, cv_confidence=bad_conf, observed_status=EvidenceOutcome.BLOCKED, observed_at=now))
                    with self.assertRaises(IntegrityError):
                        await s.commit()
                    await s.rollback()

            # D. Deletion policies with strict audit immutability preserved:
            # - work_packages.zone_id stays ON DELETE SET NULL.
            # - Inspections, InferenceJobs, ProjectFiles, and progress audit actor Users are ON DELETE RESTRICT
            #   (raises IntegrityError BEFORE the append-only trigger can ever be reached).
            async with sf() as s:
                await s.execute(delete(ConstructionZone).where(ConstructionZone.id == zone_id))
                await s.commit()
                wp_after = await s.get(WorkPackage, wp_m_id)
                self.assertIsNone(wp_after.zone_id)

            for stmt in (
                delete(Inspection).where(Inspection.id == insp_id),
                delete(InferenceJob).where(InferenceJob.id == job_id),
                delete(ProjectFile).where(ProjectFile.id == img_file_id),
                delete(User).where(User.id == other_user_id),
            ):
                async with sf() as s:
                    with self.assertRaises(IntegrityError) as ctx:
                        await s.execute(stmt)
                        await s.commit()
                    self.assertNotIn("append-only", str(ctx.exception))
                    await s.rollback()

            async with sf() as s:
                ev_after = await s.get(ProgressEvidence, ev_m_id)
                self.assertIsNotNone(ev_after)
                self.assertEqual(ev_after.inspection_id, insp_id)
                self.assertEqual(ev_after.inference_job_id, job_id)
                self.assertEqual(ev_after.project_file_id, img_file_id)
                self.assertEqual(ev_after.recorded_by, other_user_id)
                rev_after = await s.get(ProgressEvidenceReview, rev_m_id)
                self.assertIsNotNone(rev_after)
                self.assertEqual(rev_after.reviewed_by, other_user_id)
                base_after = await s.get(ProgressBaseline, base_a1_id)
                self.assertIsNotNone(base_after)
                self.assertEqual(base_after.created_by, other_user_id)
                self.assertEqual(base_after.approved_by, other_user_id)

            # E. RESTRICT deletion policies prevent losing audit/progress history
            for stmt in (
                delete(Project).where(Project.id == proj_a_id),
                delete(BIMModel).where(BIMModel.id == model_a_id),
                delete(BIMModelVersion).where(BIMModelVersion.id == ver_a_id),
                delete(ProgressBaseline).where(ProgressBaseline.id == base_a1_id),
                delete(WorkPackage).where(WorkPackage.id == wp_m_id),
                delete(WorkPackageElement).where(WorkPackageElement.id == wpe_m_id),
                delete(WorkPackageElement).where(WorkPackageElement.id == wpe_m2_id),
                delete(ProgressEvidence).where(ProgressEvidence.id == ev_m_id),
                delete(ProgressEvidence).where(ProgressEvidence.id == ev_m2_id),
            ):
                async with sf() as s:
                    with self.assertRaises(DBAPIError):
                        await s.execute(stmt)
                        await s.commit()
                    await s.rollback()

            # Confirm all rows remain intact after RESTRICT failures
            async with sf() as s:
                ev_count = len((await s.execute(select(ProgressEvidence.id).where(ProgressEvidence.id.in_([ev_m_id, ev_m2_id, ev_sup_id])))).scalars().all())
                self.assertEqual(ev_count, 3)
        finally:
            if engine is not None:
                await engine.dispose()


if __name__ == "__main__":
    unittest.main()
