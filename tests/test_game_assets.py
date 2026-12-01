"""Game-asset slicers: Godot `.tscn`/`.tres`, Unity `.unity`/`.prefab`/`.meta`.

These files carry no code to fold, so the contract is a structural digest plus an
exact block for one node/object when `symbol` names it. Fixtures are inline text:
no Godot or Unity install is needed (or allowed) in CI.
"""

import os
import shutil
import tempfile
import unittest

from tokensafe.format_parsers.game_assets import GAME_ASSET_EXTS, GameAssetSlicer
from tokensafe.skeletonizer import Skeletonizer

GODOT_SCENE = """[gd_scene load_steps=3 format=3]

[ext_resource type="Script" path="res://player.gd" id="1_abc"]
[ext_resource type="Texture2D" path="res://icon.png" id="2_def"]

[sub_resource type="RectangleShape2D" id="RectangleShape2D_1"]

[node name="Player" type="CharacterBody2D" parent="."]
script = ExtResource("1_abc")

[node name="Sprite" type="Sprite2D" parent="Player"]
texture = ExtResource("2_def")

[node name="Collision" type="CollisionShape2D" parent="Player"]
shape = SubResource("RectangleShape2D_1")
"""

GODOT_RESOURCE = """[gd_resource type="Resource" script_class="Item" load_steps=2 format=3]

[ext_resource type="Script" path="res://item.gd" id="1_a"]

[resource]
name = "Sword"
damage = 10
"""

UNITY_PREFAB = """%YAML 1.1
%TAG !u! tag:unity3d.com,2011:
--- !u!1 &100
GameObject:
  m_ObjectHideFlags: 0
  m_Name: Player
  m_Component:
  - component: {fileID: 101}
--- !u!4 &101
Transform:
  m_GameObject: {fileID: 100}
--- !u!114 &102
MonoBehaviour:
  m_GameObject: {fileID: 100}
  m_Script: {fileID: 11500000, guid: abcdef1234567890, type: 3}
"""

UNITY_META = """fileFormatVersion: 2
guid: abcdef1234567890abcdef1234567890
TextureImporter:
  internalIDToNameTable: []
  spriteMode: 1
  textureType: 8
"""

GDScript = """extends CharacterBody2D
class_name Player

signal died(reason: String)
@export var speed: float = 300.0
const GRAVITY = 980

func _ready() -> void:
    print("ready")
    speed = 100.0

func take_damage(amount: int) -> void:
    health -= amount
    if health <= 0:
        died.emit("hp")
"""


class TestGameAssetSlicer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_game_assets_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _write(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_detect_covers_every_game_extension(self):
        for ext in GAME_ASSET_EXTS:
            self.assertIsNotNone(GameAssetSlicer.detect("scene" + ext), ext)
        self.assertIsNone(GameAssetSlicer.detect("app.py"))

    def test_godot_scene_digest_keeps_the_node_tree_and_scripts(self):
        text, info = GameAssetSlicer.slice_file(self._write("player.tscn", GODOT_SCENE))
        self.assertEqual(info["kind"], "godot_scene")
        self.assertEqual(info["nodes"], 3)
        self.assertIn("3 nodes, 2 ext resources, 1 sub resources", text)
        self.assertIn("- Player [CharacterBody2D] script=res://player.gd", text)
        self.assertIn("  - Sprite [Sprite2D]", text)
        self.assertIn("sub_resources: 1x RectangleShape2D", text)
        # Instance properties are not part of the digest; a symbol returns them.
        self.assertNotIn("texture = ExtResource", text)

    def test_godot_symbol_returns_the_exact_node_block(self):
        path = self._write("player.tscn", GODOT_SCENE)
        text, info = GameAssetSlicer.slice_file(path, "Sprite")
        self.assertEqual(info["mode"], "symbol")
        self.assertEqual(info["matched"], "node")
        self.assertTrue(text.startswith('[node name="Sprite" type="Sprite2D" parent="Player"]'))
        self.assertIn('texture = ExtResource("2_def")', text)
        self.assertNotIn('[node name="Player"', text)

    def test_unknown_godot_symbol_is_reported_not_invented(self):
        text, info = GameAssetSlicer.slice_file(self._write("player.tscn", GODOT_SCENE), "Ghost")
        self.assertIsNone(info["matched"])
        self.assertIn("no node, sub-resource or property named 'Ghost'", text)

    def test_godot_resource_lists_properties(self):
        text, info = GameAssetSlicer.slice_file(self._write("item.tres", GODOT_RESOURCE))
        self.assertEqual(info["kind"], "godot_resource")
        self.assertIn('godot_resource type=Resource', text)
        self.assertIn('name = "Sword"', text)
        self.assertIn("damage = 10", text)
        self.assertIn("Script res://item.gd", text)

    def test_unity_prefab_lists_documents_and_script_guids(self):
        text, info = GameAssetSlicer.slice_file(self._write("player.prefab", UNITY_PREFAB))
        self.assertEqual(info["kind"], "unity_asset")
        self.assertEqual(info["documents"], 3)
        self.assertEqual(info["game_objects"], 1)
        self.assertIn('1x GameObject', text)
        self.assertIn('- &100 GameObject "Player"', text)
        self.assertIn("script=guid:abcdef123456", text)

    def test_unity_symbol_returns_the_gameobject_document(self):
        text, info = GameAssetSlicer.slice_file(self._write("player.prefab", UNITY_PREFAB), "Player")
        self.assertEqual(info["matched"], "GameObject")
        self.assertTrue(text.startswith("--- !u!1 &100"))
        self.assertIn("m_Name: Player", text)
        self.assertNotIn("MonoBehaviour", text)

    def test_unity_meta_reports_guid_and_importer(self):
        text, _info = GameAssetSlicer.slice_file(self._write("icon.png.meta", UNITY_META))
        self.assertIn("guid=abcdef1234567890abcdef1234567890", text)
        self.assertIn("importer=TextureImporter", text)

    def test_gdscript_skeleton_folds_bodies_and_keeps_declarations(self):
        out = Skeletonizer.skeletonize_code(GDScript, ".gd")
        for line in ("extends CharacterBody2D", "class_name Player", "signal died(reason: String)",
                     "@export var speed: float = 300.0", "const GRAVITY = 980",
                     "func take_damage(amount: int) -> void:"):
            self.assertIn(line, out)
        self.assertNotIn('print("ready")', out)
        self.assertIn("# ...", out)

    def test_gdscript_keep_symbols_preserves_one_body(self):
        out = Skeletonizer.skeletonize_code(GDScript, ".gd", keep_symbols={"take_damage"})
        self.assertIn("health -= amount", out)
        self.assertIn("died.emit", out)
        self.assertNotIn('print("ready")', out)


if __name__ == "__main__":
    unittest.main()
