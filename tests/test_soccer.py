"""Exercise each soccer league with the same offline scoreboard and replay shape."""
import datetime as dt
import unittest
from unittest.mock import patch

from sportscli import app, providers, replays, web
from tests.test_screens import make_app, press


SOCCER = [key for key, (_, _, category) in app.LEAGUES.items() if category == 'soccer']
DAY = dt.date(2026, 12, 1)
TITLE = 'Arsenal at Fixture United'
SCOREBOARD = {'events': [
    {'id': '1', 'date': '2026-12-01T20:00:00Z', 'name': TITLE,
     'status': {'type': {'state': 'in'}}, 'competitions': [{
         'competitors': [{'homeAway': side, 'team': {'displayName': name}}
                         for side, name in [('home', 'Fixture United'), ('away', 'Arsenal')]],
         'broadcasts': [{'names': ['Fixture TV']}],
     }]},
]}
REPLAY = replays.Replay('FullMatchShows', 'Arsenal vs Fixture United - December 1, 2026',
                        'https://example.test/replay')


class SoccerTests(unittest.TestCase):
    def test_terminal_schedule_lists_and_filters_each_soccer_league(self):
        for league in SOCCER:
            with self.subTest(league=league):
                with patch.object(app, 'default_day', return_value=dt.date(2026, 12, 2)), \
                     patch.object(app, 'request', return_value=SCOREBOARD) as request:
                    games = app.get_games(DAY, league)
                request.assert_called_once_with(
                    f'{app.ESPN}/{app.LEAGUES[league][1]}/scoreboard?dates=20261201&limit=300')
                self.assertEqual([(g.league, g.category, g.state) for g in games],
                                 [(league, 'soccer', 'live')])
                ui = make_app()

                def refresh():
                    ui.games = list(games)
                    ui.all_games = list(games)
                    ui.loading_games = False

                ui.refresh_games = refresh
                press(ui, 's')
                self.assertEqual(ui.mode, 'leagues')
                while list(app.LEAGUES)[ui.league_index] != league:
                    press(ui, 'Down')
                press(ui, 'Enter')
                self.assertEqual((ui.mode, ui.league), ('games', league))
                ui.render()
                rendered = ' '.join(ui.scr.text.values())
                self.assertIn(TITLE, rendered)
                self.assertIn('Fixture TV', rendered)
                ui.prompt = lambda *args, **kwargs: 'no-such-fixture'
                press(ui, 'f')
                ui.render()
                self.assertNotIn(TITLE, ' '.join(ui.scr.text.values()))
                ui.prompt = lambda *args, **kwargs: 'Arsenal'
                press(ui, 'f')
                ui.render()
                self.assertIn(TITLE, ' '.join(ui.scr.text.values()))

    def test_terminal_replays_render_for_each_soccer_league(self):
        for league in SOCCER:
            with self.subTest(league=league):
                ui = make_app()

                def refresh():
                    ui.replays = replays.games([REPLAY], ui.league)
                    ui.replay_pending = 0

                ui.refresh_replays = refresh
                press(ui, '3')
                self.assertEqual(ui.mode, 'leagues')
                while list(app.LEAGUES)[ui.league_index] != league:
                    press(ui, 'Down')
                press(ui, 'Enter')
                self.assertEqual((ui.mode, ui.league), ('replays', league))
                ui.render()
                self.assertIn('Arsenal vs Fixture United', ' '.join(ui.scr.text.values()))

    def test_phone_schedule_and_replay_lists_support_each_soccer_league(self):
        phone = web.Web({}, 'fixture')
        self.addCleanup(phone.close)
        self.assertTrue(set(SOCCER) <= {row['id'] for row in phone.leagues()})
        self.assertTrue(set(SOCCER) <= {row['id'] for row in phone.replay_leagues()})
        with patch.object(app, 'default_day', return_value=dt.date(2026, 12, 2)), \
             patch.object(app, 'request', return_value=SCOREBOARD), \
             patch.object(replays, 'recent', return_value=[REPLAY]):
            for league in SOCCER:
                with self.subTest(league=league):
                    self.assertEqual([(row['title'], row['tv']) for row in phone.game_list(league, DAY.isoformat())],
                                     [(TITLE, 'Fixture TV')])
                    self.assertEqual(phone.games[(league, '1')].league, league)
                    rows = phone.replays_list(league)
                    self.assertEqual([(row['title'], row['count']) for row in rows],
                                     [('Arsenal vs Fixture United', 1)])
                    self.assertEqual(phone.replay_games[rows[0]['id']].league, league)

    def test_provider_titles_match_observed_local_club_names(self):
        for home, away, title in [
            ('AS Roma', 'Sporting CP', 'Roma vs Sporting CP'),
            ('Bayern Munich', 'Slavia Prague', 'Bayern München vs Slavia Praha'),
        ]:
            with self.subTest(title=title):
                game = app.Game('1', title, dt.datetime(2026, 12, 8, tzinfo=dt.timezone.utc),
                                home, away, home, away, league='ucl', category='soccer')
                self.assertTrue(app.title_matches(title, game))
                self.assertFalse(app.title_matches(title.split(' vs ')[0], game))

    def test_roxie_skips_path_shared_by_two_soccer_matches(self):
        game = app.Game('1', 'Bayern Munich vs Slavia Prague',
                        dt.datetime(2026, 12, 8, tzinfo=dt.timezone.utc),
                        'Bayern Munich', 'Slavia Prague', 'Bayern Munich', 'Slavia Prague',
                        league='ucl', category='soccer')
        listing = ('<a href="/soccer-streams-2">Villarreal vs Sabah</a>'
                   '<a href="/soccer-streams-2">Bayern München vs Slavia Praha</a>')
        with patch.object(providers, 'fetch_html', return_value=(listing, 'fixture')) as fetch:
            self.assertEqual(providers.roxie_entries(game, app.title_matches), [])
        fetch.assert_called_once_with(providers.ROXIE + '/soccer', timeout=8)

    def test_sportsbite_bad_rows_do_not_hide_a_valid_soccer_match(self):
        game = app.Game('1', TITLE, dt.datetime(2026, 12, 1, 20, tzinfo=dt.timezone.utc),
                        'Fixture United', 'Arsenal', 'Fixture United', 'Arsenal',
                        league='ucl', category='soccer')
        event = {'title': 'Arsenal vs Fixture United', 'start': '2026-12-01T20:00:00Z'}
        feed = {'name': 'Fixture TV', 'manifest_url': '/selfhost/embed/s-fixture'}
        days = [{'events': None}, {'events': [
            dict(event, start='2026-12-01T20:00:00', streams=[feed]),
            dict(event, streams=3),
            dict(event, streams=[feed]),
        ]}]
        with patch.object(providers, 'fetch_json', return_value={'days': days}):
            entries = providers.sportsbite_entries(game, app.title_matches)
        self.assertEqual([entry['name'] for entry in entries], ['Fixture TV'])
