# Unit tests (black-box) that fill the gaps in the core-logic tests: the TDEE adding up,
# the macro split, the calorie floor and portion scaling of every nutrient. Expected
# values are worked out by hand from the formulas in the comments.
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services import db
from services.targets import CALORIE_FLOOR, calculate_targets
from services.tdee_engine import calculate_tdee
from integration_services import PROFILE  # man, 25, 175 cm, 75 kg, Fat Loss: TDEE 2,285 kcal

# woman, 70, 150 cm, 40 kg, few steps and no training: TDEE 1,025 kcal
SMALL_PROFILE = dict(PROFILE, age=70, sex="Female", height_cm=150, weight_kg=40,
                     daily_steps=1000, exercise_sessions=[])


class MacroEngineTests(unittest.TestCase):
    def test_tdee_is_bmr_plus_neat_eat_and_tef(self):
        for profile in (PROFILE, SMALL_PROFILE):
            with self.subTest(weight=profile["weight_kg"]):
                parts = calculate_tdee(profile)
                total = parts["bmr_kcal"] + parts["neat_kcal"] + parts["eat_kcal"] + parts["tef_kcal"]
                self.assertAlmostEqual(total, parts["tdee_kcal"], delta=1)  # each part is rounded

    def test_macro_split(self):
        # calories: 2,285 x 0.80 for fat loss = 1,828
        # protein: 1.8 g per kg = 135 g; fat: 25% of calories / 9 = 51 g
        # carbs: what is left, (1,828 - 135 x 4 - 51 x 9) / 4 = 207 g
        self.assertEqual(calculate_targets(PROFILE),
                         {"calories": 1828, "protein_g": 135, "carbs_g": 207, "fat_g": 51})

    def test_calorie_floor(self):
        # 1,025 x 0.80 = 820 kcal is below the floor, so 1,200 kcal is used,
        # and the macros are worked out from 1,200: 72 g protein, 33 g fat, 154 g carbs
        self.assertEqual(CALORIE_FLOOR, 1200)
        self.assertEqual(calculate_targets(dict(SMALL_PROFILE, fitness_goal="Fat Loss")),
                         {"calories": 1200, "protein_g": 72, "carbs_g": 154, "fat_g": 33})


class PortionScalingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db_path = patch.object(db, "DB_PATH", Path(folder.name) / "portions.db")
        db_path.start()
        self.addCleanup(db_path.stop)
        db.init_db()
        db.create_user("joe", "secret1")
        self.user_id = db.check_login("joe", "secret1")["id"]

    def test_changing_the_amount_scales_every_nutrient(self):
        # 200 g of rice logged with 260 kcal, 5 g protein, 57 g carbs and 1 g fat
        db.add_food_entry(self.user_id, "2026-12-03", "Lunch", "Rice", 260, 5, 57, 1,
                          quantity=200, quantity_unit="g")
        entry, = db.get_food_entries(self.user_id, "2026-12-03")
        db.update_food_quantity(self.user_id, "2026-12-03", entry["id"], 300)
        entry, = db.get_food_entries(self.user_id, "2026-12-03")
        # 300 g is 1.5 times as much: 390 kcal, 7.5 -> 8 g, 85.5 -> 86 g and 1.5 -> 2 g
        self.assertEqual([entry[key] for key in ("calories", "protein_g", "carbs_g", "fat_g")], [390, 8, 86, 2])


if __name__ == "__main__":
    unittest.main()