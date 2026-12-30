import ast
from pathlib import Path
import unittest

ROOT=Path(__file__).resolve().parents[1]
APP=ROOT/"streamlit_app.py"
CSS=ROOT/"assets/setta-monitor.css"

class VisualTransitionTests(unittest.TestCase):
    def test_rendered_panels_follow_selected_radio(self):
        functions={f.name:ast.unparse(f) for f in ast.parse(APP.read_text()).body if isinstance(f,ast.FunctionDef)}
        css=CSS.read_text()
        groups=[
            ("render_monitor","monitor","monitor_view",4),
            ("render_database","database","monitor_db_section_v3",5),
        ]
        for function,group,widget,count in groups:
            with self.subTest(group=group):
                body=functions[function]
                self.assertIn(f"setta_panel_{group}_",body)
                self.assertIn(f"setta-tab-loading-{group}",body)
                self.assertIn("setta-tab-ready",body)
                for i in range(count):
                    chosen=f'body:has(.st-key-{widget} [role="radio"]:nth-child({i+1})[aria-checked="true"])'
                    self.assertIn(chosen,css)
                    self.assertIn(f'{chosen} [class*="st-key-setta_panel_{group}_"]:not(.st-key-setta_panel_{group}_{i}){{display:none!important}}',css)
                    self.assertIn(f'{chosen}:not(:has(.st-key-setta_panel_{group}_{i} .setta-tab-ready)) .setta-tab-loading-{group}{{display:flex!important}}',css)

    def test_main_transition_preserves_shell_not_old_interactive_panels(self):
        css=CSS.read_text()
        self.assertIn('html[data-setta-inventory-navigating] [class*="st-key-setta_panel_"]{visibility:hidden!important;pointer-events:none!important}',css)
        self.assertNotIn('html[data-setta-inventory-navigating] [data-testid="stMainBlockContainer"] *{visibility:hidden',css)
