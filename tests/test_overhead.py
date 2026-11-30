from copy import deepcopy
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import fitz
from PIL import Image, ImageDraw
from app import server
from app.schema import new_order, selected_forms, missing
from app.checklists import CHECKLISTS, CHECK_COUNTS
from app.check_layouts import check_specs
from app.form_settings import form_config
from app.form_editor import Overlay, ACTIVE
from app.pdf_engine import generate, data_values, extras, template_path
from app.overhead import ROWS, NOTES, TEXT_BOXES, SIGNATURE_BOX
from app.signing import SIGNATURE_BOXES
from app.signing import inspect_asset

ORIGINAL=Path(__file__).resolve().parents[1]/'app/assets/templates/OH-14.pdf'

class OverheadTests(unittest.TestCase):
    def test_selection_missing_questions_and_no_guessed_answers(self):
        order=dict(new_order(),uid='overhead-test')
        self.assertNotIn('OH-14',selected_forms(order))
        order['works']=['overhead']
        self.assertIn('OH-14',selected_forms(order))
        questions=[q for q in missing(order) if q['key'].startswith('assessments.OH-14.')]
        self.assertEqual(len(questions),40)
        self.assertTrue(all('البند ' not in q['label'] for q in questions))
        order['assessments']['OH-14']=['نعم']*40
        self.assertFalse(any(q['key'].startswith('assessments.OH-14.') for q in missing(order)))
        order['mode']='inspection';self.assertNotIn('OH-14',selected_forms(order))

    def test_order_overrides_and_notes_validation(self):
        order=dict(new_order(),uid='overhead-test',works=['overhead'])
        order['checkOverrides']={'OH-14.1':'لا','OH-14.40':'لا ينطبق'}
        order['overheadNotes']={'poles':'ملاحظة خاصة'}
        server.validate(order)
        for key in ['OH-14.0','OH-14.41']:
            with self.assertRaises(ValueError):server.validate(dict(order,checkOverrides={key:'نعم'}))
        with self.assertRaises(ValueError):server.validate(dict(order,overheadNotes={'unknown':'x'}))
        self.assertEqual(new_order()['overheadNotes'],{})

    def test_shared_visibility_and_check_defaults(self):
        order=dict(new_order(),uid='overhead-test',works=['overhead'])
        settings={'formConfigs':{'OH-14':{'visibility':{'mode':'never'}}}}
        self.assertNotIn('OH-14',selected_forms(order,settings))
        self.assertFalse(any('OH-14' in q['key'] for q in missing(order,settings)))
        settings={'formConfigs':{'OH-14':{'checks':{'OH-14.1':{'mode':'fixed','value':'نعم'}}}}}
        self.assertNotIn('assessments.OH-14.0',{q['key'] for q in missing(order,settings)})

    def test_project_number_uses_order_id_and_signature_is_consultant_only(self):
        order=dict(new_order(),uid='overhead-test',id='264000001',overheadNotes={'poles':'ملاحظة'})
        with patch('app.pdf_engine.put') as put:extras(None,'OH-14',order,data_values(order))
        fields={c.kwargs['key']:c.args[1] for c in put.call_args_list}
        self.assertEqual(fields['id'],'264000001')
        self.assertEqual(fields['overheadNotes.poles'],'ملاحظة')
        self.assertEqual(SIGNATURE_BOXES['OH-14'][0][0],'inspector')
        self.assertLess(SIGNATURE_BOX[3],632.28) # The original PDC ink extends above its printed row.


@unittest.skipUnless(ORIGINAL.is_file(),'Private OH-14 PDF required for real template tests')
class OverheadPDFTests(unittest.TestCase):
    def test_all_40_positions_and_labels_are_registered(self):
        with fitz.open(ORIGINAL) as doc:specs=check_specs('OH-14',doc[0],{})
        self.assertEqual(len(ROWS),40);self.assertEqual(len(specs),40)
        self.assertEqual(len(CHECKLISTS['OH-14']),CHECK_COUNTS['OH-14'])
        for i,(row,spec) in enumerate(zip(ROWS,specs)):
            self.assertEqual(spec['id'],f'OH-14.{i+1}')
            self.assertEqual(spec['label'],row['label'])
            self.assertEqual(spec['positions']['نعم'],[sum(row['yes'])/2,(row['top']+row['bottom'])/2])
            self.assertLess(row['top'],spec['positions']['لا'][1]);self.assertLess(spec['positions']['لا'][1],row['bottom'])

    def test_original_pdc_signature_is_unchanged_with_consultant_signature(self):
        raw=ORIGINAL.read_bytes()
        image=Image.new('RGB',(120,60),'white');ImageDraw.Draw(image).line((5,50,115,5),fill='red',width=3)
        buf=io.BytesIO();image.save(buf,format='PNG');signature={'raw':buf.getvalue(),'metadata':inspect_asset(buf.getvalue(),'signature-faisal')}
        order=dict(new_order(),uid='overhead-test',id='264000001',works=['overhead'],inspector='فيصل العمري')
        original_doc=fitz.open(stream=generate(order,only_form='OH-14'),filetype='pdf')
        result=fitz.open(stream=generate(order,only_form='OH-14',assets={'signature-faisal':signature}),filetype='pdf')
        self.addCleanup(original_doc.close);self.addCleanup(result.close)
        # Compare identical export pipelines, away from JPEG block edges at the adjoining row.
        clip=fitz.Rect(30,645,300,671)
        a=original_doc[0].get_pixmap(matrix=fitz.Matrix(1.5,1.5),clip=clip).samples
        b=result[0].get_pixmap(matrix=fitz.Matrix(1.5,1.5),clip=clip).samples
        self.assertEqual(a,b)
        self.assertEqual(ORIGINAL.read_bytes(),raw)
        pdc_image=next(image for image in fitz.open(stream=raw,filetype='pdf')[0].get_image_info() if image['bbox'][1]>600)
        self.assertLess(SIGNATURE_BOX[3],pdc_image['bbox'][1])

    def test_template_only_package_preserves_existing_orders(self):
        import base64,zipfile
        with tempfile.TemporaryDirectory() as tmp,patch.object(server,'DATA',Path(tmp)/'data'),patch.object(server,'TEMPLATES',Path(tmp)/'templates'):
            order=dict(new_order(),uid='existing-order',id='264000001')
            server.put_orders([order]);buf=io.BytesIO()
            with zipfile.ZipFile(buf,'w') as z:z.writestr('templates/OH-14.pdf',ORIGINAL.read_bytes())
            result=server.restore_migration({'base64':base64.b64encode(buf.getvalue()).decode()})
            self.assertEqual(result,{'templates':1,'orders':0})
            self.assertEqual(server.state()[0],[order])
            self.assertEqual((Path(tmp)/'templates/OH-14.pdf').read_bytes(),ORIGINAL.read_bytes())
