"""DREAM-664: the tool search embeds each tool's one-liner (the line the model is shown), never a whole definition."""
import numpy as np

from dream.core import discovery
from dream.core.tool_one_liners import ONE_LINERS
from dream.core.tool_retrieval import ToolRetriever, tool_text


class Model:
    fingerprint = 'fixture-model'

    def __init__(self):
        self.seen = []

    def embed_documents(self, texts, *, titles):
        self.seen.append((list(titles), list(texts)))
        return np.array([[1., 0.] if title == 'zz_capture' else [0., 1.] for title in titles], dtype='float32')

    def embed_query(self, text):
        return np.array([1., 0.], dtype='float32')


def tool(name, description, properties=None, **extra):
    return {'type': 'function', 'function': {'name': name, 'description': description,
                                             'parameters': {'type': 'object', 'properties': properties or {}, **extra}}}


def test_a_huge_definition_reaches_the_model_as_its_one_liner():
    deep = {'target': {'type': 'object', 'description': 'x' * 9000,
                       'properties': {'inner': {'type': 'string', 'enum': ['e' * 50] * 200}}},
            'mode': {'type': 'string', 'description': 'y' * 9000}}
    big = tool('zz_capture', 'Capture   a running\nprocess. Second sentence. ' + 'Third sentence. ' * 2000, deep)
    assert tool_text(big['function']) == 'Capture a running process. Second sentence.'
    model = Model()
    found = ToolRetriever().rank([big, tool('zz_read', 'Read a file.')], 'watch a process', model)
    assert [s['function']['name'] for s in found] == ['zz_capture', 'zz_read']
    (titles, texts), = model.seen
    assert titles == ['zz_capture', 'zz_read'] and texts == ['Capture a running process. Second sentence.', 'Read a file.']
    long = tool('zz_long', 'w' * 5000)
    assert len(tool_text(long['function'])) == discovery.DESCRIPTION_CHARS


def test_the_text_is_the_line_the_catalogue_shows_the_model():
    name = next(iter(ONE_LINERS))
    written = tool(name, 'A long description that the catalogue does not show. ' * 50)
    assert tool_text(written['function']) == ONE_LINERS[name]
    for schema in (written, tool('zz_capture', 'Capture a process. It has more to say. And more.'), tool('zz_bare', '')):
        fn = schema['function']
        line = discovery.catalog_line(schema)
        assert line == (fn['name'] + ' \u2014 ' + tool_text(fn) if tool_text(fn) else fn['name'])
    assert tool_text({'name': 'zz_none', 'description': None}) == '' and tool_text('not a function') == ''
    odd = {'function': {'name': 'zz_odd', 'description': 42}}           # DREAM-668: one normaliser for both
    assert tool_text(odd['function']) == '42' and discovery.catalog_line(odd) == 'zz_odd \u2014 42'
    assert tool_text({'name': ['odd'], 'description': 'Still fine.'}) == 'Still fine.'


def test_only_a_change_to_a_one_liner_a_name_or_the_order_rebuilds_the_index():
    retriever, model = ToolRetriever(), Model()
    first = [tool('zz_capture', 'Capture a process.', {'pid': {'type': 'integer'}}), tool('zz_read', 'Read a file.')]
    assert retriever.rank(first, 'q', model) and len(model.seen) == 1
    detail = [tool('zz_capture', 'Capture a process.', {'pid': {'type': 'integer', 'minimum': 1}, 'name': {}},
                   required=['pid']), tool('zz_read', 'Read a file.')]
    assert retriever.rank(detail, 'q', model) and len(model.seen) == 1          # nothing the model is shown changed
    for changed in ([tool('zz_capture', 'Capture one process.'), first[1]],     # the one-liner
                    [tool('zz_snapshot', 'Capture a process.'), first[1]],      # the name
                    [first[1], first[0]]):                                       # the order
        before = len(model.seen)
        assert retriever.rank(changed, 'q', model) and len(model.seen) == before + 1
