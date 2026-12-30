import unittest
from scoutwise_pro_module.similarity_roles import PRESETS, distribution, overlap


class SimilarityRolesTest(unittest.TestCase):
    def test_all_profiles(self):
        self.assertEqual(len(PRESETS), 21)
        stats = {k: .5 for p in PRESETS for _, group in p['budget'] for k in group}
        for pos in {code for p in PRESETS for code in p['positions']}:
            result = distribution(pos, stats)
            self.assertAlmostEqual(sum(result.values()), 1)
            self.assertEqual(len(result), sum(pos in p['positions'] for p in PRESETS))
            self.assertFalse(distribution(pos, {}))

    def test_wing(self):
        a = {'a': .4, 'b': .35, 'c': .25}
        b = {'a': .45, 'b': .3, 'c': .25}
        self.assertAlmostEqual(overlap({'LM': a}, {'LW': b}, {'LM': 100}), .95)
        self.assertIsNone(overlap({'LM': a}, {'RW': b}, {'LM': 100}))
        self.assertIsNone(overlap({'LM': a}, {}, {'LM': 100}))

    def test_secondary(self):
        a = {'a': .8, 'b': .2}
        b = {'a': .3, 'b': .7}
        self.assertAlmostEqual(overlap({'CM': a, 'RB': b}, {'CM': a, 'RB': a},
                                       {'CM': 60, 'RB': 40}), .8)
