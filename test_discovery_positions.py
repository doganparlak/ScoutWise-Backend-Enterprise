import unittest

from scoutwise_pro_module.discovery import BUNDLES, ROLE_CODES, discovery_roles
from scoutwise_pro_module.strategy_priorities import (
    FAMILY, FORMATIONS, candidate_positions, formation_priorities,
)


class DiscoveryPositions(unittest.TestCase):
    def test_secondary_threshold_before_grouping(self):
        for counts, expected in [
            (dict(CM=60, LM=40), {'LM'}),
            (dict(CM=61, LM=39), set()),
            (dict(CM=65, LM=35), set()),
            (dict(CM=50, LM=26, LW=24), set()),
            (dict(CM=40, LM=35, LW=25), {'LM'}),
            (dict(CM=60, RM=40), set()),
        ]:
            roles = discovery_roles({'position_counts': counts})
            self.assertEqual(set(roles) & candidate_positions(['LW']), expected)

    def test_positions_and_phase_weights(self):
        self.assertEqual(set(FAMILY), ROLE_CODES)
        self.assertEqual(len(set(FAMILY.values())), 10)
        for shape in FORMATIONS:
            plan = 'General formation: ' + shape
            for role, family in FAMILY.items():
                weights = formation_priorities(plan, role)
                self.assertEqual(weights, formation_priorities(plan, family))
                self.assertLessEqual(weights.keys(), BUNDLES.keys())
                self.assertEqual(sum(weights.values()), 600)

    def test_phase_override_replaces_one_vote(self):
        base = 'General formation: 4-3-3'
        override = base + '\nFinal third formation: 3-5-2'
        old = formation_priorities(base, 'LW')
        new = formation_priorities(override, 'LM')
        self.assertEqual(sum(new.values()), 600)
        self.assertEqual(old['shooting.finishing'], 40)
        self.assertNotIn('shooting.finishing', new)
        self.assertEqual(new['passing.crossing'] - old['passing.crossing'], 35)


class DiscoveryExpansion(unittest.TestCase):
    def test_fill_and_exclude(self):
        from unittest.mock import patch
        from scoutwise_pro_module import discovery as d

        def result(ids):
            return dict(players=[dict(id=i,content={'player_id':i},discovery={}) for i in ids],
                        eligibleCount=len(ids),shortlistCount=len(ids))

        for n in (0,1,7,19,20):
            payload=d.DiscoveryIn(filters={'team':['A']},traits=['passing.long'])
            with patch.object(d,'_discover_stage',side_effect=[result(range(n,0,-1)),result(range(1,21))]) as search:
                rows=d.discover_players(None,None,payload,'tr')['players']
                self.assertEqual([x['id'] for x in rows],list(range(n,0,-1))+list(range(n+1,21)))
                self.assertEqual(search.call_count,1 if n==20 else 2)
                self.assertEqual(payload.filters.team,['A'])
                self.assertTrue(all(x['discovery'].get('relaxedFilters')==['team'] for x in rows[n:]))
        payload=d.DiscoveryIn(roles=['GK'],filters={'minAge':60},excludedPlayerKeys=['player:1'])
        with patch.object(d,'_discover_stage',side_effect=[result([]),result([]),result(range(1,21))]):
            rows=d.discover_players(None,None,payload,'en')['players']
            self.assertEqual([x['id'] for x in rows],list(range(2,21)))

    def test_order(self):
        from scoutwise_pro_module import discovery as d
        p=d.DiscoveryIn(roles=['GK'],filters=dict(team=['A'],league=['B'],nationality=['C'],minAge=30,contractStatus='loan'))
        stages=list(d._discovery_stages(p))
        self.assertEqual(len(stages),7)
        self.assertEqual(stages[-2][0].filters.minAge,28)
        self.assertTrue(all(s.roles==['GK'] for s,_ in stages))
