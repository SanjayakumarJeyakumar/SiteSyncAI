import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import os
import unittest
from uuid import uuid4

import ifcopenshell

from backend.models.progress import (
    ProgressBaseline,
    ProgressBaselineStatus,
    ProgressUnit,
    QuantitySource,
    WorkPackage,
)
from backend.services.progress_calculation_service import (
    BaselineLockedError,
    ElementProgressInput,
    ProgressConflictError,
    ProgressNotFoundError,
    ProgressValidationError,
    ProjectDimensionUnits,
    QuantityDimension,
    UnitDefinition,
    WorkPackageCalculationInput,
    calculate_element_progress,
    calculate_scope_progress,
    calculate_work_package_progress,
    extract_ifc_dimension_units,
    normalize_ifc_element_quantity,
    normalize_manual_quantity,
    normalize_quantity_value,
    validate_weight_total,
)


class TestProgressCalculationUnit(unittest.TestCase):
    def test_element_progress_states(self):
        # Missing baseline remains missing
        missing = calculate_element_progress(
            ElementProgressInput("e1", None, None, False)
        )
        self.assertFalse(missing.is_measurable)
        self.assertFalse(missing.is_verified)
        self.assertIsNone(missing.baseline_quantity)

        # Zero baseline is non-measurable
        zero_base = calculate_element_progress(
            ElementProgressInput("e2", Decimal("0"), Decimal("1"), True)
        )
        self.assertFalse(zero_base.is_measurable)
        self.assertIsNone(zero_base.verified_completed_quantity)

        # Unverified is distinct from verified zero
        unv = calculate_element_progress(
            ElementProgressInput("e3", Decimal("10"), None, False)
        )
        self.assertTrue(unv.is_measurable)
        self.assertFalse(unv.is_verified)
        self.assertIsNone(unv.verified_completed_quantity)

        # Verified zero is a valid measured result
        vz = calculate_element_progress(
            ElementProgressInput("e4", Decimal("10"), Decimal("0"), True)
        )
        self.assertTrue(vz.is_verified)
        self.assertEqual(vz.verified_completed_quantity, Decimal("0.000000"))

        # Partial completion uses exact Decimal math
        part = calculate_element_progress(
            ElementProgressInput("e5", Decimal("6.000000"), Decimal("0.70000"), True)
        )
        self.assertEqual(part.verified_completed_quantity, Decimal("4.200000"))

        # Bounds validation
        with self.assertRaises(ProgressValidationError):
            calculate_element_progress(ElementProgressInput("bad", Decimal("-1"), None, False))
        with self.assertRaises(ProgressValidationError):
            calculate_element_progress(ElementProgressInput("bad2", Decimal("5"), Decimal("1.01"), True))
        with self.assertRaises(ProgressValidationError):
            calculate_element_progress(ElementProgressInput("bad3", Decimal("5"), Decimal("-0.01"), True))
        with self.assertRaises(ProgressValidationError):
            calculate_element_progress(ElementProgressInput("bad4", Decimal("5"), None, True))

    def test_work_package_and_missing_elements(self):
        pkg = calculate_work_package_progress(
            WorkPackageCalculationInput(
                work_package_id="wp1",
                unit=ProgressUnit.M,
                weight=Decimal("60.0000"),
                is_active=True,
                is_included_in_rollup=True,
                elements=[
                    ElementProgressInput("w1", Decimal("6.000000"), Decimal("0.70000"), True),
                    ElementProgressInput("w2", Decimal("6.000000"), None, False),
                    ElementProgressInput("w3", None, None, False),
                ],
            )
        )
        self.assertTrue(pkg.has_measurable_quantity)
        self.assertEqual(pkg.total_baseline_quantity, Decimal("12.000000"))
        self.assertEqual(pkg.measured_quantity, Decimal("6.000000"))
        self.assertEqual(pkg.verified_completed_quantity, Decimal("4.200000"))
        self.assertEqual(pkg.unverified_quantity, Decimal("6.000000"))
        self.assertEqual(pkg.remaining_quantity_within_measured_scope, Decimal("1.800000"))
        self.assertEqual(pkg.actual_pct, Decimal("35.0000"))
        self.assertEqual(pkg.coverage_pct, Decimal("50.0000"))
        self.assertEqual(pkg.missing_quantity_count, 1)

    def test_empty_and_non_measurable_packages(self):
        empty = calculate_work_package_progress(
            WorkPackageCalculationInput("empty", ProgressUnit.M2, Decimal("10"), True, True, [])
        )
        self.assertFalse(empty.has_measurable_quantity)
        self.assertIsNone(empty.actual_pct)
        self.assertIsNone(empty.coverage_pct)
        self.assertIn("no elements", empty.reason.lower())

        no_meas = calculate_work_package_progress(
            WorkPackageCalculationInput(
                "nm",
                ProgressUnit.M3,
                Decimal("10"),
                True,
                True,
                [ElementProgressInput("e1", None, None, False)],
            )
        )
        self.assertFalse(no_meas.has_measurable_quantity)
        self.assertIsNone(no_meas.actual_pct)
        self.assertEqual(no_meas.missing_quantity_count, 1)

    def test_mixed_unit_scope_rollup_and_separate_unit_breakdowns(self):
        scope = calculate_scope_progress(
            baseline_id="b1",
            baseline_scope="structural",
            packages=[
                WorkPackageCalculationInput(
                    "wall_len",
                    ProgressUnit.M,
                    Decimal("60.0000"),
                    True,
                    True,
                    [
                        ElementProgressInput("w1", Decimal("6"), Decimal("0.7"), True),
                        ElementProgressInput("w2", Decimal("6"), None, False),
                    ],
                ),
                WorkPackageCalculationInput(
                    "wall_area",
                    ProgressUnit.M2,
                    Decimal("25.0000"),
                    True,
                    True,
                    [ElementProgressInput("wa1", Decimal("20"), Decimal("1"), True)],
                ),
                WorkPackageCalculationInput(
                    "floor_area",
                    ProgressUnit.M2,
                    Decimal("15.0000"),
                    True,
                    True,
                    [ElementProgressInput("fa1", Decimal("40"), Decimal("0.5"), True)],
                ),
                # Excluded inactive package must not affect weight sum or rollup
                WorkPackageCalculationInput(
                    "excluded",
                    ProgressUnit.M3,
                    Decimal("50.0000"),
                    False,
                    True,
                    [ElementProgressInput("c1", Decimal("10"), Decimal("1"), True)],
                ),
            ],
        )
        # actual = (60*35 + 25*100 + 15*50) / 100 = (2100 + 2500 + 750) / 100 = 53.5000
        # coverage = (60*50 + 25*100 + 15*100) / 100 = 70.0000
        self.assertEqual(scope.actual_pct, Decimal("53.5000"))
        self.assertEqual(scope.coverage_pct, Decimal("70.0000"))
        self.assertIsNone(scope.planned_pct)
        self.assertEqual(scope.total_weight, Decimal("100.0000"))
        self.assertEqual(set(scope.unit_breakdowns.keys()), {ProgressUnit.M, ProgressUnit.M2})
        self.assertEqual(scope.unit_breakdowns[ProgressUnit.M].total_baseline_quantity, Decimal("12.000000"))
        self.assertEqual(scope.unit_breakdowns[ProgressUnit.M2].total_baseline_quantity, Decimal("60.000000"))

    def test_invalid_weights_and_no_measurable_packages(self):
        # Exact ±0.001 Decimal boundary table using two valid [0, 100] package weights
        for pair in (
            (Decimal("50.000"), Decimal("49.999")),  # 99.999
            (Decimal("50.000"), Decimal("50.000")),  # 100.000
            (Decimal("50.000"), Decimal("50.001")),  # 100.001
        ):
            validate_weight_total(list(pair))
        for pair in (
            (Decimal("50.000"), Decimal("49.998")),  # 99.998
            (Decimal("50.000"), Decimal("50.002")),  # 100.002
        ):
            with self.assertRaises(ProgressValidationError):
                validate_weight_total(list(pair))

        with self.assertRaises(ProgressValidationError):
            validate_weight_total([Decimal("60"), Decimal("30")])
        with self.assertRaises(ProgressValidationError):
            validate_weight_total([Decimal("-1"), Decimal("101")])

        no_meas_scope = calculate_scope_progress(
            baseline_id="b2",
            baseline_scope="empty",
            packages=[
                WorkPackageCalculationInput("p1", ProgressUnit.M, Decimal("100"), True, True, []),
            ],
        )
        self.assertFalse(no_meas_scope.has_measurable_packages)
        self.assertFalse(no_meas_scope.has_measurable_quantity)
        self.assertIsNone(no_meas_scope.actual_pct)
        self.assertEqual(no_meas_scope.coverage_pct, Decimal("0.0000"))
        self.assertEqual(no_meas_scope.measurable_weight, Decimal("0.0000"))
        self.assertEqual(no_meas_scope.unmeasurable_weight, Decimal("100.0000"))
        self.assertEqual(no_meas_scope.measurable_weight_pct, Decimal("0.0000"))
        self.assertEqual(no_meas_scope.unmeasurable_package_count, 1)
        self.assertEqual(no_meas_scope.unmeasurable_package_ids, ("p1",))

    def test_scope_rollup_with_unmeasurable_package(self):
        # Exact Phase 4.3B.2 M2 example:
        # A: weight=60, actual=40%, cov=100%
        # B: weight=40, no elements (unmeasurable)
        scope = calculate_scope_progress(
            baseline_id="bm2",
            baseline_scope="s",
            packages=[
                WorkPackageCalculationInput(
                    "A",
                    ProgressUnit.M2,
                    Decimal("60"),
                    True,
                    True,
                    [ElementProgressInput("a1", Decimal("100"), Decimal("0.4"), True)],
                ),
                WorkPackageCalculationInput(
                    "B",
                    ProgressUnit.M3,
                    Decimal("40"),
                    True,
                    True,
                    [],
                ),
            ],
        )
        self.assertEqual(scope.total_weight, Decimal("100.0000"))
        self.assertEqual(scope.measurable_weight, Decimal("60.0000"))
        self.assertEqual(scope.unmeasurable_weight, Decimal("40.0000"))
        self.assertEqual(scope.measurable_weight_pct, Decimal("60.0000"))
        self.assertEqual(scope.actual_pct, Decimal("40.0000"))
        self.assertEqual(scope.coverage_pct, Decimal("60.0000"))
        self.assertEqual(scope.actual_pct_scope, "measurable_packages_only")
        self.assertEqual(scope.unmeasurable_package_count, 1)
        self.assertEqual(scope.unmeasurable_package_ids, ("B",))
        self.assertTrue(scope.has_measurable_quantity)

        # Also test mapped elements with missing quantities only
        miss_scope = calculate_scope_progress(
            baseline_id="bm3",
            baseline_scope="s",
            packages=[
                WorkPackageCalculationInput(
                    "A",
                    ProgressUnit.M2,
                    Decimal("60"),
                    True,
                    True,
                    [ElementProgressInput("a1", Decimal("100"), Decimal("0.4"), True)],
                ),
                WorkPackageCalculationInput(
                    "C",
                    ProgressUnit.M3,
                    Decimal("40"),
                    True,
                    True,
                    [ElementProgressInput("c1", None, None, False)],
                ),
            ],
        )
        self.assertEqual(miss_scope.actual_pct, Decimal("40.0000"))
        self.assertEqual(miss_scope.coverage_pct, Decimal("60.0000"))
        self.assertEqual(miss_scope.unmeasurable_package_ids, ("C",))


class TestIFCUnitNormalization(unittest.TestCase):
    def test_real_building_architecture_unit_extraction_and_normalization(self):
        model = ifcopenshell.open("datasets/bim_samples/Building-Architecture.ifc")
        units = extract_ifc_dimension_units(model)
        self.assertEqual(units.length.source_unit, "mm")
        self.assertEqual(units.length.conversion_factor, Decimal("0.001"))
        self.assertEqual(units.area.source_unit, "m2")
        self.assertEqual(units.area.conversion_factor, Decimal("1.0"))
        self.assertEqual(units.volume.source_unit, "m3")
        self.assertEqual(units.volume.conversion_factor, Decimal("1.0"))

        sample_qto = {
            "Qto_WallBaseQuantities": {
                "Length": 6000.0,
                "NetSideArea": 21.154415587728412,
                "NetVolume": 4.230883117545889,
            }
        }
        res_len = normalize_ifc_element_quantity(
            sample_qto,
            property_path="Qto_WallBaseQuantities.Length",
            dimension_units=units,
            target_unit=ProgressUnit.M,
            quantity_source=QuantitySource.QTO_LENGTH,
        )
        self.assertEqual(res_len.source_quantity, Decimal("6000.000000"))
        self.assertEqual(res_len.baseline_quantity, Decimal("6.000000"))
        self.assertEqual(res_len.source_unit, "mm")

        res_area = normalize_ifc_element_quantity(
            sample_qto,
            property_path="Qto_WallBaseQuantities.NetSideArea",
            dimension_units=units,
            target_unit=ProgressUnit.M2,
            quantity_source=QuantitySource.QTO_NET_SIDE_AREA,
        )
        self.assertEqual(res_area.baseline_quantity, Decimal("21.154416"))

        res_vol = normalize_ifc_element_quantity(
            sample_qto,
            property_path="Qto_WallBaseQuantities.NetVolume",
            dimension_units=units,
            target_unit=ProgressUnit.M3,
            quantity_source=QuantitySource.QTO_NET_VOLUME,
        )
        self.assertEqual(res_vol.baseline_quantity, Decimal("4.230883"))

        # Missing property stays missing
        missing = normalize_ifc_element_quantity(
            sample_qto,
            property_path="Qto_WallBaseQuantities.GrossVolume",
            dimension_units=units,
            target_unit=ProgressUnit.M3,
            quantity_source=QuantitySource.QTO_NET_VOLUME,
        )
        self.assertEqual(missing.quantity_source, QuantitySource.MISSING)
        self.assertIsNone(missing.baseline_quantity)

    def test_metre_count_manual_and_invalid_units(self):
        # Metre length conversion
        m_res = normalize_quantity_value(
            "12.5",
            source_unit="m",
            target_unit=ProgressUnit.M,
            quantity_source=QuantitySource.QTO_LENGTH,
        )
        self.assertEqual(m_res.baseline_quantity, Decimal("12.500000"))

        # Manual BOQ and count
        boq = normalize_manual_quantity("15.25", source_unit="m3", target_unit=ProgressUnit.M3)
        self.assertEqual(boq.quantity_source, QuantitySource.MANUAL_BOQ)
        cnt = normalize_manual_quantity(3, source_unit="each", target_unit=ProgressUnit.COUNT)
        self.assertEqual(cnt.quantity_source, QuantitySource.COUNT)
        self.assertEqual(cnt.baseline_quantity, Decimal("3.000000"))

        # Reject fractional count
        with self.assertRaises(ProgressValidationError):
            normalize_manual_quantity("1.5", source_unit="count", target_unit=ProgressUnit.COUNT)

        # Reject unsupported unit
        with self.assertRaises(ProgressValidationError):
            normalize_quantity_value(
                10,
                source_unit="furlongs",
                target_unit=ProgressUnit.M,
                quantity_source=QuantitySource.MANUAL_BOQ,
            )

        # Reject invalid conversion factor
        with self.assertRaises(ProgressValidationError):
            normalize_quantity_value(
                10,
                source_unit="mm",
                target_unit=ProgressUnit.M,
                quantity_source=QuantitySource.QTO_LENGTH,
                conversion_factor_override=0,
            )

        # Missing unit definition in ProjectDimensionUnits
        with self.assertRaises(ProgressValidationError):
            normalize_ifc_element_quantity(
                {"Qto_WallBaseQuantities": {"Length": 5000}},
                property_path="Qto_WallBaseQuantities.Length",
                dimension_units=ProjectDimensionUnits(length=None),
                target_unit=ProgressUnit.M,
                quantity_source=QuantitySource.QTO_LENGTH,
            )

        # Dimension mismatch rejected
        with self.assertRaises(ProgressValidationError):
            normalize_ifc_element_quantity(
                {"Qto_WallBaseQuantities": {"Length": 5000}},
                property_path="Qto_WallBaseQuantities.Length",
                dimension_units=ProjectDimensionUnits(
                    length=UnitDefinition(QuantityDimension.LENGTH, "mm", Decimal("0.001"), ProgressUnit.M)
                ),
                target_unit=ProgressUnit.M2,
                quantity_source=QuantitySource.QTO_LENGTH,
            )

    def test_ifc_semantic_quantity_types_count_and_conversion_based_units(self):
        from backend.services.ifc_processing_service import (
            QUANTITY_TYPES_META_KEY,
            extract_ifc_metadata_from_model,
        )

        # Build a minimal IFC4 model with IfcConversionBasedUnit (FOOT) and IfcQuantityCount
        model = ifcopenshell.file(schema="IFC4")
        dim_exp = model.create_entity("IfcDimensionalExponents", 1, 0, 0, 0, 0, 0, 0)
        si_metre = model.create_entity("IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE")
        measure_with_unit = model.create_entity(
            "IfcMeasureWithUnit",
            ValueComponent=model.create_entity("IfcLengthMeasure", 0.3048),
            UnitComponent=si_metre,
        )
        foot_unit = model.create_entity(
            "IfcConversionBasedUnit",
            Dimensions=dim_exp,
            UnitType="LENGTHUNIT",
            Name="foot",
            ConversionFactor=measure_with_unit,
        )
        si_area = model.create_entity("IfcSIUnit", UnitType="AREAUNIT", Name="SQUARE_METRE")
        si_vol = model.create_entity("IfcSIUnit", UnitType="VOLUMEUNIT", Name="CUBIC_METRE")
        unit_assignment = model.create_entity("IfcUnitAssignment", Units=[foot_unit, si_area, si_vol])
        model.create_entity("IfcProject", GlobalId=ifcopenshell.guid.new(), Name="ConvProj", UnitsInContext=unit_assignment)

        units = extract_ifc_dimension_units(model)
        self.assertEqual(units.length.source_unit, "foot")
        self.assertEqual(units.length.conversion_factor, Decimal("0.3048"))
        # 10 feet -> 3.048000 m
        conv_res = normalize_quantity_value(
            10,
            source_unit=units.length.source_unit,
            target_unit=ProgressUnit.M,
            quantity_source=QuantitySource.QTO_LENGTH,
            conversion_factor_override=units.length.conversion_factor,
        )
        self.assertEqual(conv_res.baseline_quantity, Decimal("3.048000"))

        # Real IfcQuantityCount + Length/Area/Volume entities in synthetic IFC4 model
        wall = model.create_entity("IfcWall", GlobalId=ifcopenshell.guid.new(), Name="TestWall")
        q_len = model.create_entity("IfcQuantityLength", Name="CustomLen", LengthValue=10.0)
        q_area = model.create_entity("IfcQuantityArea", Name="CustomArea", AreaValue=25.0)
        q_vol = model.create_entity("IfcQuantityVolume", Name="CustomVol", VolumeValue=5.0)
        q_cnt = model.create_entity("IfcQuantityCount", Name="PanelCount", CountValue=4)
        el_qty = model.create_entity(
            "IfcElementQuantity",
            GlobalId=ifcopenshell.guid.new(),
            Name="Qto_CustomWall",
            Quantities=[q_len, q_area, q_vol, q_cnt],
        )
        model.create_entity(
            "IfcRelDefinesByProperties",
            GlobalId=ifcopenshell.guid.new(),
            RelatedObjects=[wall],
            RelatingPropertyDefinition=el_qty,
        )

        extracted = extract_ifc_metadata_from_model(model)
        qtos = extracted.elements[0].quantities_json
        self.assertIn(QUANTITY_TYPES_META_KEY, qtos)
        meta = qtos[QUANTITY_TYPES_META_KEY]["Qto_CustomWall"]
        self.assertEqual(meta["CustomLen"]["ifc_type"], "IfcQuantityLength")
        self.assertEqual(meta["CustomArea"]["ifc_type"], "IfcQuantityArea")
        self.assertEqual(meta["CustomVol"]["ifc_type"], "IfcQuantityVolume")
        self.assertEqual(meta["PanelCount"]["ifc_type"], "IfcQuantityCount")

        # Normalizer uses explicit metadata even for non-standard property name "CustomLen"
        r_len = normalize_ifc_element_quantity(
            qtos,
            property_path="Qto_CustomWall.CustomLen",
            dimension_units=units,
            target_unit=ProgressUnit.M,
            quantity_source=QuantitySource.QTO_LENGTH,
            allow_name_inference_fallback=False,
        )
        self.assertEqual(r_len.baseline_quantity, Decimal("3.048000"))

        r_cnt = normalize_ifc_element_quantity(
            qtos,
            property_path="Qto_CustomWall.PanelCount",
            dimension_units=units,
            target_unit=ProgressUnit.COUNT,
            quantity_source=QuantitySource.COUNT,
            allow_name_inference_fallback=False,
        )
        self.assertEqual(r_cnt.baseline_quantity, Decimal("4.000000"))

        # Backward compatibility: old record without __quantity_types__ works with fallback=True,
        # rejected when fallback=False.
        old_qtos = {"Qto_WallBaseQuantities": {"Length": 10.0}}
        old_ok = normalize_ifc_element_quantity(
            old_qtos,
            property_path="Qto_WallBaseQuantities.Length",
            dimension_units=units,
            target_unit=ProgressUnit.M,
            quantity_source=QuantitySource.QTO_LENGTH,
        )
        self.assertEqual(old_ok.baseline_quantity, Decimal("3.048000"))
        with self.assertRaises(ProgressValidationError):
            normalize_ifc_element_quantity(
                old_qtos,
                property_path="Qto_WallBaseQuantities.Length",
                dimension_units=units,
                target_unit=ProgressUnit.M,
                quantity_source=QuantitySource.QTO_LENGTH,
                allow_name_inference_fallback=False,
            )

        # Unsupported explicit ifc_type rejected without guessing
        bad_meta_qtos = {
            "Qto_WallBaseQuantities": {"Length": 10.0},
            QUANTITY_TYPES_META_KEY: {
                "Qto_WallBaseQuantities": {"Length": {"ifc_type": "IfcQuantityTime", "unit": None}}
            },
        }
        with self.assertRaises(ProgressValidationError):
            normalize_ifc_element_quantity(
                bad_meta_qtos,
                property_path="Qto_WallBaseQuantities.Length",
                dimension_units=units,
                target_unit=ProgressUnit.M,
                quantity_source=QuantitySource.QTO_LENGTH,
            )


@unittest.skipUnless(
    os.getenv("TEST_DATABASE_URL"),
    "Requires dedicated TEST_DATABASE_URL pointing to sitesyncai_concurrency_test.",
)
class TestProgressServicesPostgreSQL(unittest.IsolatedAsyncioTestCase):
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

    async def test_baseline_lifecycle_work_packages_and_concurrent_approval(self):
        from sqlalchemy import select

        from backend.models.bim import BIMElement, BIMModel, BIMModelVersion
        from backend.models.project import Project
        from backend.models.project_file import ProjectFile, ProjectFileType
        from backend.models.user import User
        from backend.services.progress_baseline_service import (
            approve_baseline,
            create_draft_baseline,
        )
        from backend.services.work_package_service import (
            create_work_package,
            import_ifc_quantity_to_work_package,
            load_scope_progress,
            load_work_package_progress,
            map_bim_element_to_work_package,
            set_manual_boq_quantity,
            update_work_package,
        )

        engine = None
        try:
            engine, sf = await self._create_verified_engine()
            tag = uuid4().hex[:10]
            user_id = uuid4()
            proj_a_id, proj_b_id = uuid4(), uuid4()
            file_a_id = uuid4()
            model_a_id = uuid4()
            ver_a_id = uuid4()
            el_wall_id, el_noq_id = uuid4(), uuid4()

            async with sf() as s:
                s.add(User(id=user_id, google_id=f"svc-{tag}", email=f"svc-{tag}@example.test", full_name="Svc", is_active=True, email_verified=True))
                await s.flush()
                s.add_all([
                    Project(id=proj_a_id, project_name=f"SA-{tag}", owner_id=user_id),
                    Project(id=proj_b_id, project_name=f"SB-{tag}", owner_id=user_id),
                ])
                await s.flush()
                s.add_all([
                    ProjectFile(id=file_a_id, project_id=proj_a_id, uploaded_by=user_id, original_filename="a.ifc", stored_filename=f"{file_a_id}.ifc", file_type=ProjectFileType.BIM, file_format="ifc", mime_type="application/x-step", storage_path=f"/nonexistent/{file_a_id}.ifc", file_size=10),
                    BIMModel(id=model_a_id, project_id=proj_a_id, name="MA", created_by=user_id),
                ])
                await s.flush()
                s.add(BIMModelVersion(id=ver_a_id, bim_model_id=model_a_id, project_file_id=file_a_id, version_number=1, sha256="e" * 64, is_active=True))
                await s.flush()
                s.add_all([
                    BIMElement(id=el_wall_id, bim_model_version_id=ver_a_id, global_id=f"W1-{tag}", ifc_class="IfcWall", quantities_json={"Qto_WallBaseQuantities": {"Length": 6000.0, "NetVolume": 4.230883}}),
                    BIMElement(id=el_noq_id, bim_model_version_id=ver_a_id, global_id=f"W2-{tag}", ifc_class="IfcWall", quantities_json=None),
                ])
                await s.commit()

            # Cross-project model ownership rejected
            async with sf() as s:
                with self.assertRaises(ProgressNotFoundError):
                    await create_draft_baseline(
                        s,
                        project_id=proj_b_id,
                        bim_model_id=model_a_id,
                        bim_model_version_id=ver_a_id,
                        name="Cross",
                        created_by=user_id,
                    )

            # Create draft baseline v1
            async with sf() as s:
                b1 = await create_draft_baseline(
                    s,
                    project_id=proj_a_id,
                    bim_model_id=model_a_id,
                    bim_model_version_id=ver_a_id,
                    baseline_scope="structural",
                    name="Rev 1",
                    created_by=user_id,
                )
                self.assertEqual(b1.revision_number, 1)
                self.assertEqual(b1.status, ProgressBaselineStatus.DRAFT)

            # Create two packages totaling 90 first -> approval rejected
            async with sf() as s:
                wp1 = await create_work_package(s, baseline_id=b1.id, project_id=proj_a_id, code="WLEN", name="Walls", unit=ProgressUnit.M, weight=Decimal("60"))
                wp2 = await create_work_package(s, baseline_id=b1.id, project_id=proj_a_id, code="WVOL", name="Concrete", unit=ProgressUnit.M3, weight=Decimal("30"))

            # Duplicate code rejected
            async with sf() as s:
                with self.assertRaises(ProgressConflictError):
                    await create_work_package(s, baseline_id=b1.id, project_id=proj_a_id, code="WLEN", name="Dup", unit=ProgressUnit.M, weight=Decimal("10"))

            # Approval fails on weight sum 90 != 100
            async with sf() as s:
                with self.assertRaises(ProgressValidationError):
                    await approve_baseline(s, baseline_id=b1.id, project_id=proj_a_id, approved_by=user_id)

            # Update wp2 weight to 40
            async with sf() as s:
                await update_work_package(s, work_package_id=wp2.id, project_id=proj_a_id, weight=Decimal("40"))

            # Import real IFC quantity (6000 mm -> 6.000000 m) and missing element
            units = ProjectDimensionUnits(
                length=UnitDefinition(QuantityDimension.LENGTH, "mm", Decimal("0.001"), ProgressUnit.M),
                volume=UnitDefinition(QuantityDimension.VOLUME, "m3", Decimal("1"), ProgressUnit.M3),
            )
            async with sf() as s:
                wpe1 = await import_ifc_quantity_to_work_package(
                    s,
                    work_package_id=wp1.id,
                    project_id=proj_a_id,
                    bim_element_id=el_wall_id,
                    property_path="Qto_WallBaseQuantities.Length",
                    dimension_units=units,
                    quantity_source=QuantitySource.QTO_LENGTH,
                )
                self.assertEqual(wpe1.baseline_quantity, Decimal("6.000000"))
                self.assertEqual(wpe1.source_unit, "mm")

                wpe_miss = await import_ifc_quantity_to_work_package(
                    s,
                    work_package_id=wp1.id,
                    project_id=proj_a_id,
                    bim_element_id=el_noq_id,
                    property_path="Qto_WallBaseQuantities.Length",
                    dimension_units=units,
                    quantity_source=QuantitySource.QTO_LENGTH,
                )
                self.assertEqual(wpe_miss.quantity_source, QuantitySource.MISSING)
                self.assertIsNone(wpe_miss.baseline_quantity)

                wpe_boq = await set_manual_boq_quantity(
                    s,
                    work_package_id=wp2.id,
                    project_id=proj_a_id,
                    bim_element_id=el_wall_id,
                    raw_value=Decimal("4.5"),
                    source_unit="m3",
                )
                self.assertEqual(wpe_boq.quantity_source, QuantitySource.MANUAL_BOQ)
                self.assertEqual(wpe_boq.baseline_quantity, Decimal("4.500000"))

            # Duplicate element mapping rejected
            async with sf() as s:
                with self.assertRaises(ProgressConflictError):
                    await map_bim_element_to_work_package(
                        s,
                        work_package_id=wp1.id,
                        project_id=proj_a_id,
                        bim_element_id=el_wall_id,
                        quantity_source=QuantitySource.MISSING,
                    )

            # Approve b1
            async with sf() as s:
                approved_b1 = await approve_baseline(s, baseline_id=b1.id, project_id=proj_a_id, approved_by=user_id)
                self.assertEqual(approved_b1.status, ProgressBaselineStatus.APPROVED)

            # Approved baseline is locked
            async with sf() as s:
                with self.assertRaises(BaselineLockedError):
                    await create_work_package(s, baseline_id=b1.id, project_id=proj_a_id, name="Late", unit=ProgressUnit.M, weight=Decimal("0"))
                with self.assertRaises(BaselineLockedError):
                    await update_work_package(s, work_package_id=wp1.id, project_id=proj_a_id, name="Late")
                with self.assertRaises(BaselineLockedError):
                    await map_bim_element_to_work_package(s, work_package_id=wp2.id, project_id=proj_a_id, bim_element_id=el_noq_id)

            # Batched loaders work cleanly (zero accepted evidence => 0% actual, 0% coverage)
            async with sf() as s:
                wp_res = await load_work_package_progress(s, work_package_id=wp1.id, project_id=proj_a_id)
                self.assertEqual(wp_res.total_baseline_quantity, Decimal("6.000000"))
                self.assertEqual(wp_res.missing_quantity_count, 1)
                self.assertEqual(wp_res.actual_pct, Decimal("0.0000"))
                scope_res = await load_scope_progress(s, baseline_id=b1.id, project_id=proj_a_id)
                self.assertEqual(scope_res.actual_pct, Decimal("0.0000"))
                self.assertEqual(scope_res.coverage_pct, Decimal("0.0000"))
                self.assertIsNone(scope_res.planned_pct)

            # Empty included active package must be rejected on approval
            async with sf() as s:
                b_empty = await create_draft_baseline(s, project_id=proj_a_id, bim_model_id=model_a_id, bim_model_version_id=ver_a_id, baseline_scope="empty_check", name="Empty Rev", created_by=user_id)
                wp_empty = await create_work_package(s, baseline_id=b_empty.id, project_id=proj_a_id, code="EMPTY_WP", name="Empty Pkg", unit=ProgressUnit.M, weight=Decimal("100"))
                wp_empty_id = wp_empty.id
                with self.assertRaises(ProgressValidationError) as ctx:
                    await approve_baseline(s, baseline_id=b_empty.id, project_id=proj_a_id, approved_by=user_id)
                self.assertIn("EMPTY_WP", str(ctx.exception))

            # Concurrent duplicate element mapping: exactly 1 succeeds, 1 raises ProgressConflictError
            async def _map_el():
                async with sf() as s:
                    return await map_bim_element_to_work_package(
                        s,
                        work_package_id=wp_empty_id,
                        project_id=proj_a_id,
                        bim_element_id=el_wall_id,
                        quantity_source=QuantitySource.MISSING,
                    )

            map_results = await asyncio.gather(_map_el(), _map_el(), return_exceptions=True)
            map_ok = [r for r in map_results if not isinstance(r, BaseException)]
            map_err = [r for r in map_results if isinstance(r, ProgressConflictError)]
            self.assertEqual(len(map_ok), 1, f"map_results={map_results!r}")
            self.assertEqual(len(map_err), 1, f"map_results={map_results!r}")
            async with sf() as s:
                from backend.models.progress import WorkPackageElement
                mapped_rows = list(
                    (
                        await s.execute(
                            select(WorkPackageElement.id).where(
                                WorkPackageElement.work_package_id == wp_empty_id
                            )
                        )
                    ).scalars().all()
                )
                self.assertEqual(len(mapped_rows), 1)

            # Create two more draft baselines b2 and b3 in the same scope (with mapped elements)
            # and approve concurrently
            async with sf() as s:
                b2 = await create_draft_baseline(s, project_id=proj_a_id, bim_model_id=model_a_id, bim_model_version_id=ver_a_id, baseline_scope="structural", name="Rev 2", created_by=user_id)
                wp_b2 = await create_work_package(s, baseline_id=b2.id, project_id=proj_a_id, code="ALL", name="All", unit=ProgressUnit.M, weight=Decimal("100"))
                await map_bim_element_to_work_package(s, work_package_id=wp_b2.id, project_id=proj_a_id, bim_element_id=el_noq_id, quantity_source=QuantitySource.MISSING)
                b3 = await create_draft_baseline(s, project_id=proj_a_id, bim_model_id=model_a_id, bim_model_version_id=ver_a_id, baseline_scope="structural", name="Rev 3", created_by=user_id)
                wp_b3 = await create_work_package(s, baseline_id=b3.id, project_id=proj_a_id, code="ALL", name="All", unit=ProgressUnit.M, weight=Decimal("100"))
                await map_bim_element_to_work_package(s, work_package_id=wp_b3.id, project_id=proj_a_id, bim_element_id=el_noq_id, quantity_source=QuantitySource.MISSING)

            # Approval rollback test: inject controlled failure after superseding prior approved
            # baseline (b1) but before commit; verify b1 remains APPROVED and b2 remains DRAFT.
            from unittest.mock import patch
            from backend.services import progress_baseline_service as bl_svc

            with patch.object(bl_svc, "validate_weight_total", wraps=bl_svc.validate_weight_total):
                async with sf() as s:
                    orig_commit = s.commit

                    async def _failing_commit():
                        raise RuntimeError("injected approval commit failure")

                    s.commit = _failing_commit
                    try:
                        with self.assertRaisesRegex(RuntimeError, "injected approval commit failure"):
                            await approve_baseline(s, baseline_id=b2.id, project_id=proj_a_id, approved_by=user_id)
                    finally:
                        s.commit = orig_commit
                    await s.rollback()

            async with sf() as s:
                b1_chk = await s.get(ProgressBaseline, b1.id)
                b2_chk = await s.get(ProgressBaseline, b2.id)
                self.assertEqual(b1_chk.status, ProgressBaselineStatus.APPROVED)
                self.assertEqual(b2_chk.status, ProgressBaselineStatus.DRAFT)

            async def _approve(bid):
                async with sf() as s:
                    return await approve_baseline(s, baseline_id=bid, project_id=proj_a_id, approved_by=user_id)

            results = await asyncio.gather(_approve(b2.id), _approve(b3.id), return_exceptions=True)
            for r in results:
                if isinstance(r, BaseException):
                    self.fail(f"Concurrent approval failed unexpectedly: {r!r}")

            async with sf() as s:
                rows = list(
                    (
                        await s.execute(
                            select(ProgressBaseline).where(
                                ProgressBaseline.project_id == proj_a_id,
                                ProgressBaseline.baseline_scope == "structural",
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                approved = [r for r in rows if r.status is ProgressBaselineStatus.APPROVED]
                superseded = [r for r in rows if r.status is ProgressBaselineStatus.SUPERSEDED]
                self.assertEqual(len(approved), 1)
                self.assertEqual(len(superseded), 2)
        finally:
            if engine is not None:
                await engine.dispose()


if __name__ == "__main__":
    unittest.main()
