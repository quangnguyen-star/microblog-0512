#!/usr/bin/env python
"""Static checks of the QA seed, bin/qa-seed.py.

The seed needs the app, a database and a QA run to run, so these tests read its source and never import
it. They keep the parts it makes, and the keys the QA suites read from it, from shrinking unnoticed, and
keep the three things its workers depend on in place: the budget that starts with the process, the pool a
worker drops, and the login username put back before they fork.
"""
import ast
import glob
import os
import re
import unittest

ROOT = os.path.dirname(os.path.abspath(__file__))
SEED = os.path.join(ROOT, 'bin', 'qa-seed.py')

# Every part the seed makes, in the order their values are merged. A part added or dropped changes this
# list on purpose, in the same commit.
EXPECTED_PARTS = ('rows', 'legacy import', 'moderation', 'AI moderation', 'direct messages', 'events',
                  'AI feed 1', 'AI feed 2', 'creator economy')

# The sub-parts build_ai_feed makes. A sub-part added or dropped changes this list on purpose.
EXPECTED_AI_FEED_PARTS = ('the tags', 'trending', 'the tag summary', 'the For-you feed', 'the digest',
                          'the articles', 'the content plan', 'the agents',
                          'translation, warnings and edits', 'the practice rooms')

# What a key the QA runner takes is made of (SEED_KEY in bin/qa-seed.py).
KEY_CHARACTERS = re.compile(r'[a-z0-9_]*')
# The fixed text a key built by an f-string must have, at the least: with less, its pattern matches nearly any key.
TEMPLATE_FIXED_MIN = 5
# A read of an id: {{secret:QA_SEED_<KEY>}}, $QA_SEED_<KEY> or ${QA_SEED_<KEY>}. The prose of a suite that names
# QA_SEED_CMD, or a glob such as QA_SEED_EV_*, reads no key.
SUITE_READ = re.compile(r'(?:\{\{secret:|\$\{?)QA_SEED_([A-Za-z0-9_]+)(?![A-Za-z0-9_*])')


def seed_tree():
    with open(SEED, encoding='utf-8') as source:
        return ast.parse(source.read())


def top_level_value(tree, name):
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == name for target in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f'bin/qa-seed.py no longer defines {name}')


def builder_names(tree):
    """The part names part_builds() returns a function for."""
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == 'part_builds':
            returned = [stmt.value for stmt in ast.walk(node) if isinstance(stmt, ast.Return)]
            return [key.value for key in returned[0].keys]
    raise AssertionError('bin/qa-seed.py no longer defines part_builds')


def ai_feed_part_names(tree):
    """The sub-parts build_ai_feed has a function for: the keys of its `builds` dict."""
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == 'build_ai_feed':
            for stmt in ast.walk(node):
                if (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Dict)
                        and any(isinstance(t, ast.Name) and t.id == 'builds' for t in stmt.targets)):
                    return [key.value for key in stmt.value.keys]
    raise AssertionError('bin/qa-seed.py: build_ai_feed no longer has a builds dict')


def function_named(tree, name):
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f'bin/qa-seed.py no longer defines {name}')


def call_lines(node, name):
    """The lines, inside `node`, of the calls to `name` (a function, or a method of any object)."""
    return [call.lineno for call in ast.walk(node) if isinstance(call, ast.Call) and (
        (isinstance(call.func, ast.Name) and call.func.id == name)
        or (isinstance(call.func, ast.Attribute) and call.func.attr == name))]


def key_template(node):
    """The pattern an f-string can print a key as, with a group for each value in it, or None.

    None when the text it fixes holds what a key cannot hold (a space, a capital: that is a body, not a key),
    or fewer than TEMPLATE_FIXED_MIN characters: `f'{name}'` would match every key there is.
    """
    fixed = ''.join(piece.value for piece in node.values if isinstance(piece, ast.Constant))
    if not KEY_CHARACTERS.fullmatch(fixed) or len(fixed) < TEMPLATE_FIXED_MIN:
        return None
    return re.compile(''.join(re.escape(piece.value) if isinstance(piece, ast.Constant) else '([a-z0-9_]+)'
                              for piece in node.values))


def printable_keys(tree):
    """What the seed can print a key as: (names, templates).

    The names are every string literal (so the keys of a dict literal and of `ids['x'] = ...`), and the
    keywords of an update() or dict() call, which print a key as `values.update(af_new_tag=...)` does. The
    templates are the f-strings that can make a key, as patterns (see key_template).
    """
    names, templates = set(), []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            names.add(node.value)
        elif isinstance(node, ast.JoinedStr):
            template = key_template(node)
            if template is not None:
                templates.append(template)
        elif isinstance(node, ast.Call) and (
                (isinstance(node.func, ast.Attribute) and node.func.attr == 'update')
                or (isinstance(node.func, ast.Name) and node.func.id == 'dict')):
            names.update(keyword.arg for keyword in node.keywords if keyword.arg)
    return names, templates


def can_print(key, names, templates):
    """Whether the seed can print `key`: it is a name, or a template makes it from words the seed has.

    The words are the parts of the key a template leaves to a variable, split at underscores: a persona or a
    label the seed no longer has leaves its keys unprinted even though the f-string that builds them is still
    there. It stays a floor, not a proof: a word the seed has for another reason counts.
    """
    if key in names:
        return True
    for template in templates:
        found = template.fullmatch(key)
        if found and all(word in names for part in found.groups() for word in part.split('_') if word):
            return True
    return False


def suite_keys(text):
    """The lower-case keys `text` reads as {{secret:QA_SEED_<KEY>}}, $QA_SEED_<KEY> or ${QA_SEED_<KEY>}."""
    return {key.lower() for key in SUITE_READ.findall(text)}


def keys_read_by_suites():
    """The keys the QA suites and scripts read."""
    found = set()
    paths = glob.glob(os.path.join(ROOT, 'qa', 'suites', '*.json'))
    paths += [path for path in glob.glob(os.path.join(ROOT, 'qa', 'scripts', '**'), recursive=True)
              if os.path.isfile(path)]
    for path in paths:
        with open(path, encoding='utf-8', errors='ignore') as handle:
            found.update(suite_keys(handle.read()))
    return found


class SeedPartsCase(unittest.TestCase):
    def setUp(self):
        self.tree = seed_tree()

    def test_the_parts_are_the_expected_ones(self):
        self.assertEqual(top_level_value(self.tree, 'PART_NAMES'), EXPECTED_PARTS)

    def test_every_part_has_a_builder(self):
        self.assertEqual(sorted(builder_names(self.tree)), sorted(EXPECTED_PARTS))

    def test_every_part_is_made_by_exactly_one_worker(self):
        made = [name for group in top_level_value(self.tree, 'WORKER_GROUPS') for name in group]
        self.assertEqual(sorted(made), sorted(EXPECTED_PARTS))

    def test_moderation_is_made_before_ai_moderation_by_the_same_worker(self):
        # The moderation sweep flags every report older than OVERDUE_HOURS in the database, and the
        # reports of the AI moderation part are older than that.
        groups = top_level_value(self.tree, 'WORKER_GROUPS')
        sharing = [group for group in groups if 'AI moderation' in group]
        self.assertEqual(len(sharing), 1)
        self.assertLess(sharing[0].index('moderation'), sharing[0].index('AI moderation'))


class AiFeedHalvesCase(unittest.TestCase):
    def setUp(self):
        self.tree = seed_tree()

    def test_build_ai_feed_makes_the_expected_sub_parts(self):
        self.assertEqual(sorted(ai_feed_part_names(self.tree)), sorted(EXPECTED_AI_FEED_PARTS))

    def test_the_two_halves_make_every_sub_part_once(self):
        halves = top_level_value(self.tree, 'AI_FEED_HALVES')
        self.assertEqual(len(halves), 2)
        made = [name for half in halves for name in half]
        self.assertEqual(sorted(made), sorted(EXPECTED_AI_FEED_PARTS))


class SeedWorkersCase(unittest.TestCase):
    def setUp(self):
        self.tree = seed_tree()

    def test_a_worker_drops_the_pool_it_inherited_without_closing_its_sockets(self):
        start_worker = function_named(self.tree, 'start_worker')
        disposals = [call for call in ast.walk(start_worker) if isinstance(call, ast.Call)
                     and isinstance(call.func, ast.Attribute) and call.func.attr == 'dispose']
        self.assertEqual(len(disposals), 1)
        self.assertEqual([(keyword.arg, ast.literal_eval(keyword.value)) for keyword in disposals[0].keywords],
                         [('close', False)])
        self.assertLess(disposals[0].lineno, min(call_lines(start_worker, 'worker_outcome')))

    def test_the_login_username_is_put_back_before_the_first_worker_starts(self):
        make_parts = function_named(self.tree, 'make_parts_in_workers')
        self.assertLess(max(call_lines(make_parts, 'put_login_username_back')),
                        min(call_lines(make_parts, 'start_worker')))

    def test_the_budget_counts_from_the_start_of_the_process(self):
        started = [node.lineno for node in self.tree.body if isinstance(node, ast.Assign)
                   and any(isinstance(target, ast.Name) and target.id == 'PROCESS_STARTED'
                           for target in node.targets)]
        imported = [node.lineno for node in self.tree.body if isinstance(node, (ast.Import, ast.ImportFrom))
                    and [alias.name for alias in node.names] != ['time']]
        self.assertEqual(len(started), 1)
        self.assertLess(started[0], min(imported))
        began = [node.value.id for node in ast.walk(function_named(self.tree, 'main'))
                 if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name)
                 and any(isinstance(target, ast.Name) and target.id == 'began' for target in node.targets)]
        self.assertEqual(began, ['PROCESS_STARTED'])


class SeedKeysCase(unittest.TestCase):
    def test_the_suites_read_keys(self):
        # A check that read none would pass whatever the seed prints.
        self.assertTrue(keys_read_by_suites())

    def test_every_key_a_suite_reads_can_still_be_printed(self):
        names, templates = printable_keys(seed_tree())
        missing = sorted(key for key in keys_read_by_suites() if not can_print(key, names, templates))
        self.assertEqual(missing, [], 'keys the QA suites read that bin/qa-seed.py no longer prints (a key '
                                      'built by an f-string counts when the seed has each word it puts in)')

    def test_the_seed_does_not_print_a_key_nothing_makes(self):
        names, templates = printable_keys(seed_tree())
        for key in ('zz_made_up_key', 'af_made_up_key', 'af_nosuchpersona_password', 'bm_first_made_up_id'):
            self.assertFalse(can_print(key, names, templates), key)


# The values seed_security prints for the security scenarios of qa/suites/m0n-217-security.json.
EXPECTED_SECURITY_KEYS = ('sc_api_user_id', 'sc_api_username', 'sc_api_password', 'sc_api_email', 'sc_post_id')
# What the rows part merged before the security values: none of them may be dropped.
EARLIER_ROW_KEYS = ('test_username', 'test_password', 'test_user_id', 'test_feed_post', 'other_username',
                    'other_post')
EARLIER_ROW_SPREADS = ('message_ids', 'bookmark_ids', 'first_use_ids', 'hiding_ids', 'country_ids', 'gif_ids')


def returned_dict(function):
    """The dict literal `function` returns last."""
    returned = [node.value for node in ast.walk(function)
                if isinstance(node, ast.Return) and isinstance(node.value, ast.Dict)]
    if not returned:
        raise AssertionError(f'{function.name} returns no dict literal')
    return returned[-1]


class SecuritySeedCase(unittest.TestCase):
    def setUp(self):
        self.tree = seed_tree()

    def test_seed_security_prints_the_keys_the_security_suite_reads(self):
        printed = [key.value for key in returned_dict(function_named(self.tree, 'seed_security')).keys]
        self.assertEqual(sorted(printed), sorted(EXPECTED_SECURITY_KEYS))

    def test_the_security_persona_gets_a_generated_password(self):
        function = function_named(self.tree, 'seed_security')
        self.assertTrue(call_lines(function, 'token_urlsafe'))
        self.assertTrue(call_lines(function, 'set_persona_password'))

    def test_the_security_post_is_older_than_what_tops_home_and_explore(self):
        function = function_named(self.tree, 'seed_security')
        posts = [call for call in ast.walk(function)
                 if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == 'Post']
        self.assertEqual(len(posts), 1)
        self.assertIn('timestamp', [keyword.arg for keyword in posts[0].keywords])

    def test_the_docstring_names_the_security_persona_among_the_users_who_can_sign_in(self):
        docstring = ast.get_docstring(self.tree)
        sign_in = docstring[docstring.index('only the seed test user'):]
        self.assertIn('seed_security', sign_in)

    def test_the_rows_part_merges_the_security_values_and_keeps_the_earlier_ones(self):
        rows = function_named(self.tree, 'seed_rows')
        self.assertTrue(call_lines(rows, 'seed_security'))
        merged = returned_dict(rows)
        literal = [key.value for key in merged.keys if isinstance(key, ast.Constant)]
        spread = [value.id for key, value in zip(merged.keys, merged.values)
                  if key is None and isinstance(value, ast.Name)]
        self.assertTrue(set(EARLIER_ROW_KEYS) <= set(literal), literal)
        self.assertTrue(set(EARLIER_ROW_SPREADS) <= set(spread), spread)
        self.assertIn('security_ids', spread)

    def test_the_security_suite_reads_keys_the_seed_prints(self):
        path = os.path.join(ROOT, 'qa', 'suites', 'm0n-217-security.json')
        with open(path, encoding='utf-8') as handle:
            read = {key for key in suite_keys(handle.read()) if key.startswith('sc_')}
        self.assertTrue(read)
        self.assertTrue(read <= set(EXPECTED_SECURITY_KEYS), sorted(read - set(EXPECTED_SECURITY_KEYS)))


class SuiteReadsCase(unittest.TestCase):
    def test_only_a_read_of_an_id_names_a_key(self):
        text = ('"{{secret:QA_SEED_TEST_USERNAME}}" "$QA_SEED_DM_X_CID" "${QA_SEED_AF_Y}" '
                'the QA_SEED_CMD script, QA_SEED_EV_*, {{secret:QA_SEED_MESSAGE_*}}, $QA_SEED_<KEY>')
        self.assertEqual(sorted(suite_keys(text)), ['af_y', 'dm_x_cid', 'test_username'])


class PrintableKeysCase(unittest.TestCase):
    """The check of the keys means something only while it can say no."""

    def can_print(self, key, source):
        return can_print(key, *printable_keys(ast.parse(source)))

    def test_a_literal_key_is_printable_and_another_is_not(self):
        self.assertTrue(self.can_print('co_code', "ids = {'co_code': 1}"))
        self.assertFalse(self.can_print('co_made_up', "ids = {'co_code': 1}"))

    def test_the_keywords_of_update_and_dict_are_keys(self):
        self.assertTrue(self.can_print('af_new_tag', 'values.update(af_new_tag=1)'))
        self.assertTrue(self.can_print('af_new_tag', 'ids = dict(af_new_tag=1)'))
        self.assertFalse(self.can_print('af_new_tag', 'make(af_new_tag=1)'))

    def test_an_f_string_that_fixes_nothing_is_not_a_catch_all(self):
        source = "ids[f'{name}'] = 1\nday = f'{start:%Y-%m-%d}'\nbody = f'{tag} {what} {nonce}'"
        self.assertFalse(self.can_print('af_made_up_key', source))

    def test_an_f_string_prints_only_keys_of_its_own_shape(self):
        source = "for name in ('first',):\n    ids[f'bm_{name}_post_id'] = 1"
        self.assertTrue(self.can_print('bm_first_post_id', source))
        self.assertFalse(self.can_print('bm_first_username', source))
        self.assertFalse(self.can_print('ah_first_post_id', source))

    def test_an_f_string_prints_only_with_a_word_the_seed_has(self):
        source = "for name in ('first',):\n    ids[f'bm_{name}_post_id'] = 1"
        self.assertFalse(self.can_print('bm_second_post_id', source))


if __name__ == '__main__':
    unittest.main()
