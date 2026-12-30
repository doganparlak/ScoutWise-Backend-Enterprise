import unittest
from fastapi import HTTPException
from scoutwise_pro_module.discovery import BUNDLES
from scoutwise_pro_module.strategy_fit_verdict import assess_plan
from scoutwise_pro_module.strategy_priorities import FORMATIONS


class PlanFitTest(unittest.TestCase):
    def test_bands(self):
        for value, label in [(0,'weak'), (.4,'limited'), (.5,'conditional'),
                             (.6,'strong'), (.7,'strong'), (.701,'very_strong')]:
            stats = dict.fromkeys(BUNDLES, value)
            result = assess_plan('Style: Balanced', {'CM':100}, {'CM':stats})
            self.assertEqual(result['key'], label)
            self.assertEqual(result['score'], round(value * 100, 1))

    def test_shape_and_secondary_role(self):
        stats = {'LM':dict.fromkeys(BUNDLES,.2), 'LB':dict.fromkeys(BUNDLES,.8)}
        for shape in FORMATIONS:
            plan = 'Style: Balanced\nGeneral formation: ' + shape
            result = assess_plan(plan, {'LM':60,'LB':40},stats)
            self.assertEqual(result['role'],'LB')
            self.assertEqual(assess_plan(plan,{'LM':65},stats)['key'],'weak')
            self.assertEqual(assess_plan(plan,{'LM':60,'LB':40},stats),result)

    def test_missing_not_zero(self):
        with self.assertRaises(HTTPException):
            assess_plan('Style: Balanced',{'CM':100},{'CM':{'passing.connection':1}})
