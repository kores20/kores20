import unittest
from unittest.mock import patch
from app.schema import new_order, missing
from app.pdf_engine import extras, data_values

class LVCoordinatesTests(unittest.TestCase):
    def keys(self, order, settings=None):
        return {q['key'] for q in missing(order, settings)}

    def test_required_for_old_and_new_orders_and_explicit_skip(self):
        order=new_order()
        self.assertTrue({'coordinateX','coordinateY'} <= self.keys(order))
        order.pop('coordinateX');order.pop('coordinateY')
        self.assertTrue({'coordinateX','coordinateY'} <= self.keys(order))
        order.update(coordinateX='00123.456789',coordinateY='-18.123456')
        self.assertFalse({'coordinateX','coordinateY'} & self.keys(order))
        order['coordinateX']='';order['skipped']=['coordinateX']
        self.assertNotIn('coordinateX',self.keys(order))

    def test_visibility_and_field_rules(self):
        order=new_order()
        settings={'formConfigs':{'LV':{'visibility':{'mode':'never'}}}}
        self.assertFalse({'coordinateX','coordinateY'} & self.keys(order,settings))
        order['mode']='inspection'
        self.assertFalse({'coordinateX','coordinateY'} & self.keys(order))
        order['mode']='bundle'
        settings={'formConfigs':{'LV':{'fields':{'coordinateX':{'mode':'fixed','text':'1'},'coordinateY':{'mode':'blank'}}}}}
        self.assertFalse({'coordinateX','coordinateY'} & self.keys(order,settings))

    def test_pdf_positions_and_precision(self):
        order=dict(new_order(),coordinateX='00123.456789',coordinateY='-18.123456')
        with patch('app.pdf_engine.put') as put:
            extras(None,'LV',order,data_values(order))
        fields={c.kwargs.get('key'):c.args for c in put.call_args_list}
        self.assertEqual(fields['coordinateX'][1],'00123.456789')
        self.assertEqual(fields['coordinateY'][1],'-18.123456')
        self.assertEqual(fields['coordinateX'][2],[158,133.5,330,147])
