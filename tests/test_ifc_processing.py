from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend.services import ifc_processing_service as svc

SAMPLES_DIR = Path(__file__).resolve().parent.parent / "datasets" / "bim_samples"
ARCH_SAMPLE = SAMPLES_DIR / "Building-Architecture.ifc"
STRUCT_SAMPLE = SAMPLES_DIR / "Building-Structural.ifc"


class _FakeEntity:
    def __init__(self, ifc_class, global_id, name=None, tag=None, elevation=None, representation=None, **kwargs):
        self._class = ifc_class
        self.GlobalId = global_id
        self.Name = name
        self.Tag = tag
        self.Elevation = elevation
        self.Representation = representation
        for k, v in kwargs.items():
            setattr(self, k, v)

    def is_a(self, target=None):
        if target is None:
            return self._class
        return self._class == target


class _FakeModel:
    def __init__(self, schema="IFC4", by_type_map=None):
        self.schema = schema
        self._map = by_type_map or {}

    def by_type(self, type_name):
        return list(self._map.get(type_name, ()))


class TestIFCProcessingUnit(unittest.TestCase):
    def test_missing_file_raises_processing_error(self):
        with self.assertRaises(svc.IFCProcessingError):
            svc.extract_ifc_metadata(SAMPLES_DIR / "does_not_exist.ifc")

    def test_invalid_ifc_content_raises_processing_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.ifc"
            bad.write_text("NOT AN IFC FILE", encoding="utf-8")
            with self.assertRaises(svc.IFCProcessingError):
                svc.extract_ifc_metadata(bad)

    def test_duplicate_and_blank_global_ids_flagged(self):
        storey = _FakeEntity("IfcBuildingStorey", "S1", name="Level 1", elevation=0.0)
        wall_1 = _FakeEntity("IfcWall", "W1", name="Wall A", representation=object())
        wall_dup = _FakeEntity("IfcWall", "W1", name="Wall Dup")
        wall_blank = _FakeEntity("IfcWall", "   ", name="Wall Blank")
        fake_model = _FakeModel(
            schema="IFC4",
            by_type_map={
                "IfcProject": [_FakeEntity("IfcProject", "P1", name="Proj")],
                "IfcBuildingStorey": [storey],
                "IfcProduct": [wall_1, wall_dup, wall_blank],
            },
        )
        with (
            patch.object(svc.ifc_unit_util, "calculate_unit_scale", return_value=1.0),
            patch.object(svc.ifc_element_util, "get_container", return_value=storey),
            patch.object(svc.ifc_element_util, "get_psets", return_value={}),
        ):
            result = svc.extract_ifc_metadata_from_model(fake_model)

        self.assertEqual(result.element_count, 1)
        self.assertEqual(result.storey_count, 1)
        self.assertEqual(result.elements_with_geometry, 1)
        self.assertEqual(result.duplicate_global_ids, ("W1",))
        self.assertEqual(result.elements[0].storey_global_id, "S1")
        self.assertIsNone(result.elements[0].properties_json)
        self.assertIsNone(result.elements[0].quantities_json)
        self.assertGreaterEqual(len(result.warnings), 2)

    @unittest.skipUnless(ARCH_SAMPLE.is_file(), "Building-Architecture.ifc not present")
    def test_extract_building_architecture_sample_and_determinism(self):
        first = svc.extract_ifc_metadata(ARCH_SAMPLE)
        second = svc.extract_ifc_metadata(ARCH_SAMPLE)

        self.assertEqual(first.project.schema, "IFC4")
        self.assertEqual(first.storey_count, 1)
        self.assertEqual(first.element_count, 20)
        self.assertEqual(first.class_counts.get("IfcWall"), 4)
        self.assertGreater(first.elements_with_geometry, 0)
        self.assertEqual(first.duplicate_global_ids, ())

        # Verify Qto extraction on walls without inventing Psets, plus semantic type metadata.
        walls = [e for e in first.elements if e.ifc_class == "IfcWall"]
        qto_wall = next(w for w in walls if w.quantities_json and "Qto_WallBaseQuantities" in w.quantities_json)
        self.assertIn(svc.QUANTITY_TYPES_META_KEY, qto_wall.quantities_json)
        w_meta = qto_wall.quantities_json[svc.QUANTITY_TYPES_META_KEY]["Qto_WallBaseQuantities"]
        self.assertEqual(w_meta["Length"]["ifc_type"], "IfcQuantityLength")
        self.assertEqual(w_meta["NetSideArea"]["ifc_type"], "IfcQuantityArea")
        self.assertEqual(w_meta["NetVolume"]["ifc_type"], "IfcQuantityVolume")

        # Deterministic output across runs (excluding timing).
        self.assertEqual(first.storeys, second.storeys)
        self.assertEqual(first.elements, second.elements)
        self.assertEqual(first.class_counts, second.class_counts)

    @unittest.skipUnless(STRUCT_SAMPLE.is_file(), "Building-Structural.ifc not present")
    def test_extract_building_structural_sample(self):
        result = svc.extract_ifc_metadata(STRUCT_SAMPLE)
        self.assertTrue(result.project.schema.startswith("IFC"))
        self.assertGreater(result.element_count, 0)
        self.assertEqual(result.duplicate_global_ids, ())


    def test_nested_storey_resolution_and_cycle_protection(self):
        storey = _FakeEntity("IfcBuildingStorey", "S_NESTED", name="Level 2", elevation=3.0)
        space = _FakeEntity("IfcSpace", "SP1", name="Room 201")
        chair = _FakeEntity("IfcFurniture", "CH1", name="Chair")

        def _container(obj):
            if obj is chair:
                return space
            if obj is space:
                return storey
            return None

        with patch.object(svc.ifc_element_util, "get_container", side_effect=_container):
            self.assertEqual(svc._resolve_storey_global_id(chair, {"S_NESTED"}), "S_NESTED")

        # Cycle protection: A -> B -> A must terminate and return None.
        node_a = _FakeEntity("IfcSpace", "A")
        node_b = _FakeEntity("IfcSpatialZone", "B")
        with patch.object(
            svc.ifc_element_util,
            "get_container",
            side_effect=lambda obj: node_b if obj is node_a else node_a,
        ):
            self.assertIsNone(svc._resolve_storey_global_id(node_a, {"S_NESTED"}))

    def test_oversized_fields_rejected_without_silent_truncation_and_boundary_allowed(self):
        boundary_name = "N" * svc.MAX_NAME_LENGTH
        boundary_tag = "T" * svc.MAX_TAG_LENGTH
        ok_wall = _FakeEntity("IfcWall", "W_OK", name=boundary_name, tag=boundary_tag)
        oversized_name = _FakeEntity("IfcWall", "W_LONG_NAME", name="X" * (svc.MAX_NAME_LENGTH + 1))
        oversized_tag = _FakeEntity("IfcWall", "W_LONG_TAG", tag="Y" * (svc.MAX_TAG_LENGTH + 1))

        fake_model = _FakeModel(
            schema="IFC4",
            by_type_map={
                "IfcProject": [_FakeEntity("IfcProject", "P1", name="Proj")],
                "IfcBuildingStorey": [],
                "IfcProduct": [ok_wall, oversized_name, oversized_tag],
            },
        )
        with (
            patch.object(svc.ifc_unit_util, "calculate_unit_scale", return_value=1.0),
            patch.object(svc.ifc_element_util, "get_container", return_value=None),
            patch.object(svc.ifc_element_util, "get_psets", return_value={"Pset_WallCommon": {"LoadBearing": True}, "Qto_WallBaseQuantities": {"Length": 4.2}}),
        ):
            result = svc.extract_ifc_metadata_from_model(fake_model)

        self.assertEqual(result.element_count, 1)
        self.assertEqual(result.elements[0].name, boundary_name)
        self.assertEqual(result.elements[0].tag, boundary_tag)
        self.assertEqual(result.elements[0].properties_json, {"Pset_WallCommon": {"LoadBearing": True}})
        self.assertEqual(result.elements[0].quantities_json, {"Qto_WallBaseQuantities": {"Length": 4.2}})
        self.assertEqual(result.project.length_unit_scale, 1.0)
        self.assertEqual(len(result.warnings), 2)
        self.assertTrue(any("W_LONG_NAME" in w for w in result.warnings))
        self.assertTrue(any("W_LONG_TAG" in w for w in result.warnings))


    def test_validate_glb_rejects_empty_bad_magic_and_bad_json(self):
        import struct

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "empty.glb"
            p.write_bytes(b"")
            self.assertFalse(svc.validate_glb_file(p).valid)

            bad_magic = Path(tmp) / "bad_magic.glb"
            bad_magic.write_bytes(struct.pack("<4sII", b"NOPE", 2, 20) + struct.pack("<II", 0, 0x4E4F534A))
            self.assertFalse(svc.validate_glb_file(bad_magic).valid)

            bad_json = Path(tmp) / "bad_json.glb"
            payload = b"{not-json"
            bad_json.write_bytes(
                struct.pack("<4sII", b"glTF", 2, 20 + len(payload))
                + struct.pack("<II", len(payload), 0x4E4F534A)
                + payload
            )
            self.assertFalse(svc.validate_glb_file(bad_json).valid)

    def test_validate_glb_identity_and_binary_buffer_checks(self):
        import json
        import struct

        def _make_glb(gltf_obj: dict, bin_bytes: bytes = b"") -> bytes:
            json_bytes = json.dumps(gltf_obj).encode("utf-8")
            pad = (4 - (len(json_bytes) % 4)) % 4
            json_bytes += b" " * pad
            chunks = struct.pack("<II", len(json_bytes), 0x4E4F534A) + json_bytes
            if bin_bytes:
                bpad = (4 - (len(bin_bytes) % 4)) % 4
                bdata = bin_bytes + (b"\x00" * bpad)
                chunks += struct.pack("<II", len(bdata), 0x004E4942) + bdata
            return struct.pack("<4sII", b"glTF", 2, 12 + len(chunks)) + chunks

        with tempfile.TemporaryDirectory() as tmp:
            # Duplicate & empty-name mesh nodes + unexpected name
            dup_glb = Path(tmp) / "dup.glb"
            dup_glb.write_bytes(
                _make_glb(
                    {
                        "nodes": [
                            {"name": "GID1", "mesh": 0},
                            {"name": "GID1", "mesh": 0},
                            {"mesh": 0},
                            {"name": "EXTRA", "mesh": 0},
                        ],
                        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
                        "accessors": [{"bufferView": 0, "componentType": 5126, "type": "VEC3", "count": 1}],
                        "bufferViews": [{"byteOffset": 0, "byteLength": 12}],
                    },
                    struct.pack("<fff", 1.0, 2.0, 3.0),
                )
            )
            res = svc.validate_glb_file(dup_glb, expected_global_ids={"GID1"})
            self.assertFalse(res.valid)
            self.assertEqual(res.duplicate_node_names, ("GID1",))
            self.assertEqual(res.missing_identity_nodes, (2,))
            self.assertEqual(res.unexpected_node_names, ("EXTRA",))

            # Raw float32 NaN vertex inside BIN chunk
            nan_glb = Path(tmp) / "nan.glb"
            nan_glb.write_bytes(
                _make_glb(
                    {
                        "nodes": [{"name": "GID_OK", "mesh": 0}],
                        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
                        "accessors": [
                            {
                                "bufferView": 0,
                                "componentType": 5126,
                                "type": "VEC3",
                                "count": 1,
                                "min": [0.0, 0.0, 0.0],
                                "max": [1.0, 1.0, 1.0],
                            }
                        ],
                        "bufferViews": [{"byteOffset": 0, "byteLength": 12}],
                    },
                    struct.pack("<fff", 0.0, float("nan"), 1.0),
                )
            )
            res_nan = svc.validate_glb_file(nan_glb)
            self.assertFalse(res_nan.valid)
            self.assertTrue(any("non-finite" in e for e in res_nan.errors))

            # bufferView exceeding BIN chunk length
            ovf_glb = Path(tmp) / "ovf.glb"
            ovf_glb.write_bytes(
                _make_glb(
                    {
                        "nodes": [{"name": "GID_OK", "mesh": 0}],
                        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
                        "accessors": [{"bufferView": 0, "componentType": 5126, "type": "VEC3", "count": 1}],
                        "bufferViews": [{"byteOffset": 0, "byteLength": 64}],
                    },
                    struct.pack("<fff", 1.0, 2.0, 3.0),
                )
            )
            res_ovf = svc.validate_glb_file(ovf_glb)
            self.assertFalse(res_ovf.valid)
            self.assertTrue(any("exceeds BIN chunk" in e for e in res_ovf.errors))


if __name__ == "__main__":
    unittest.main()
