from copy import deepcopy
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import fitz
from PIL import Image, ImageChops
from app import server
from app.schema import DEFAULTS, QUESTIONS, new_order
from app.pdf_engine import data_values, draw_form
from app.form_editor import ACTIVE, Overlay
from app.checklists import CHECK_COUNTS, checklist_catalog
from app.checklist_views import checklist_row_image, _row_image


class SafetyOptionsTests(unittest.TestCase):
    def test_default_and_independent_order_values(self):
        defaults=deepcopy(DEFAULTS)
        a=new_order();b=new_order()
        a['safetyRows'][0][0]='ملاحظة خاصة';a['safetyRows'][1][2]=''
        self.assertEqual(data_values(a)['safety.0.0'],'ملاحظة خاصة')
        self.assertEqual(data_values(a)['safety.1.2'],'')
        self.assertEqual(b['safetyRows'],defaults['safetyRows'])
        self.assertEqual(DEFAULTS,defaults)
        a.pop('safetyRows')
        self.assertEqual(data_values(a)['safety.0.0'],defaults['safetyRows'][0][0])

    def test_per_order_edit_overrides_fixed_or_blank_text_in_pdf(self):
        doc=fitz.open();page=doc.new_page(width=612,height=792)
        self.addCleanup(doc.close)
        order=dict(new_order(),uid='safety-a')
        order['safetyRows'][0][:2]=['ملاحظة خاصة','']
        order['safetyEdits']=['safety.0.0','safety.0.1']
        config={'fields':{'safety.0.0':{'mode':'blank'},'safety.0.1':{'mode':'fixed','text':'توريد'}}}
        original=deepcopy(config)
        overlay=Overlay('22',config,capture=True);token=ACTIVE.set(overlay)
        try:draw_form(page,None,'22',order)
        finally:ACTIVE.reset(token)
        values={f['id']:f['example'] for f in overlay.fields if f['kind']=='text'}
        self.assertEqual(values['safety.0.0'],'ملاحظة خاصة')
        self.assertEqual(values['safety.0.1'],'')
        self.assertEqual(config,original)
        other=Overlay('22',config,capture=True);token=ACTIVE.set(other)
        try:draw_form(page,None,'22',new_order())
        finally:ACTIVE.reset(token)
        other_values={f['id']:f['example'] for f in other.fields if f['kind']=='text'}
        self.assertEqual(other_values['safety.0.0'],'')
        self.assertEqual(other_values['safety.0.1'],'توريد')

    def test_invalid_override_keys_cannot_override_other_text(self):
        for edits in [['inspector'],['safety.3.0'],'safety.0.0',[None]]:
            with self.subTest(edits=edits),self.assertRaises(ValueError):
                server.validate(dict(new_order(),uid='safe',safetyEdits=edits))

    def test_all_manual_checks_have_wording_or_inline_original(self):
        catalog=checklist_catalog(QUESTIONS)
        for tag,count in CHECK_COUNTS.items():
            self.assertEqual(len(catalog[tag]),count)
            for index,row in enumerate(catalog[tag]):
                if row['label'].startswith('البند '):
                    self.assertEqual(row['image'],f'/api/checklist/row?tag={tag}&index={index}')
                else:self.assertTrue(row['label'])
        self.assertEqual(catalog['07'][1]['number'],'2.1')
        self.assertIn('محول التيار',catalog['24'][3]['label'])

    def test_inline_crop_from_original_and_invalid_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'26.pdf'
            doc=fitz.open();p=doc.new_page(width=612,height=792)
            p.insert_text((370,188),'Actual printed question',fontsize=10)
            p.insert_text((30,650),'PRIVATE SIGNATURE NOT IN QUESTION',fontsize=10)
            doc.save(path);doc.close()
            with patch('app.checklist_views.template_path',return_value=path):
                raw=checklist_row_image('26',0)
                image=Image.open(io.BytesIO(raw)).convert('RGB')
                self.assertLess(image.height,100)
                self.assertIsNotNone(ImageChops.difference(image,Image.new('RGB',image.size,'white')).getbbox())
                self.assertEqual(raw,checklist_row_image('26',0))
                for tag,index in [('../secret',0),('26',-1),('26',13),('inspector',0)]:
                    with self.assertRaises(ValueError):checklist_row_image(tag,index)
        _row_image.cache_clear()
