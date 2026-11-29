from copy import deepcopy
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import fitz
from app import server
from app.schema import DEFAULTS, QUESTIONS, new_order
from app.pdf_engine import data_values, draw_form
from app.form_editor import ACTIVE, Overlay
from app.checklists import CHECK_COUNTS, checklist_catalog
from app.checklist_text import fill_template_labels, question_text, _template_labels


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

    def test_all_manual_checks_use_text_catalog_without_images(self):
        catalog=checklist_catalog(QUESTIONS)
        for tag,count in CHECK_COUNTS.items():
            self.assertEqual(len(catalog[tag]),count)
            for row in catalog[tag]:
                self.assertNotIn('image',row)
                self.assertTrue(row['label'])
        self.assertEqual(catalog['07'][1]['number'],'2.1')
        self.assertIn('محول التيار',catalog['24'][3]['label'])

    def test_question_text_and_unavailable_rows_are_not_invented(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'26.pdf'
            doc=fitz.open();page=doc.new_page(width=612,height=792)
            page.insert_text((370,188),'Actual printed question',fontsize=10)
            page.insert_text((570,188),'1',fontsize=10)
            page.insert_text((30,650),'PRIVATE SIGNATURE NOT IN QUESTION',fontsize=10)
            doc.save(path);doc.close()
            with patch('app.checklist_text.template_path',return_value=path):
                catalog=fill_template_labels(checklist_catalog(QUESTIONS))
                self.assertEqual(catalog['26'][0]['label'],'Actual printed question')
                self.assertTrue(catalog['26'][0]['textAvailable'])
                self.assertFalse(catalog['26'][1]['textAvailable'])
                self.assertNotIn('PRIVATE',str(catalog))
                self.assertEqual(catalog,fill_template_labels(checklist_catalog(QUESTIONS)))
        _template_labels.cache_clear()

    def test_arabic_is_written_in_reading_order(self):
        with fitz.open() as doc:
            page=doc.new_page();clip=fitz.Rect(350,150,590,210)
            page.insert_htmlbox(clip,'<div dir="rtl">هل تم ربط كابل؟</div>')
            self.assertEqual(question_text(page,clip,0),'هل تم ربط كابل؟')

    def test_visual_arabic_pdf_is_reordered_without_reversing_words(self):
        with fitz.open() as doc:
            page=doc.new_page()
            page.insert_font(fontname='Haya',fontfile=str(Path(__file__).resolve().parents[1]/'app/assets/haya-regular.otf'))
            page.insert_text((370,180),'؟لباك طبر مت له',fontname='Haya',fontsize=10)
            self.assertEqual(question_text(page,fitz.Rect(350,155,590,190),0),'هل تم ربط كابل؟')
