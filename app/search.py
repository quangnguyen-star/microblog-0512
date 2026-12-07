import math
from flask import current_app

# What the document of a post that is open to everyone says in required_tier_id.
# A document without the field was written before posts carried it, so the
# search treats it as locked rather than as open.
OPEN_TIER = 0


def add_to_index(index, model):
    if not current_app.elasticsearch:
        return
    payload = {}
    for field in model.__searchable__:
        payload[field] = getattr(model, field)
    if hasattr(model, 'hidden'):
        payload['hidden'] = bool(model.hidden)
    if hasattr(model, 'required_tier_id'):
        # Every post says whether it is subscriber-only (OPEN_TIER when it is
        # not) and whose it is, so a search can leave out the posts the viewer
        # may not read and never has to guess about a document without them.
        payload['required_tier_id'] = (
            OPEN_TIER if model.required_tier_id is None
            else model.required_tier_id)
        payload['user_id'] = model.user_id
    current_app.elasticsearch.index(index=index, id=model.id, document=payload)


def remove_from_index(index, model):
    if not current_app.elasticsearch:
        return
    current_app.elasticsearch.delete(index=index, id=model.id)


def search_page(index, query, page, per_page, fields, include_hidden,
                extra_filter=None):
    body = {'multi_match': {'query': query, 'fields': fields}}
    if not include_hidden or extra_filter:
        body = {'bool': {'must': [body]}}
        if not include_hidden:
            body['bool']['must_not'] = [{'term': {'hidden': True}}]
        if extra_filter:
            body['bool']['filter'] = [extra_filter]
    search = current_app.elasticsearch.search(
        index=index, query=body, from_=(page - 1) * per_page, size=per_page)
    ids = [int(hit['_id']) for hit in search['hits']['hits']]
    return ids, search['hits']['total']['value']


def query_index(index, query, page, per_page, fields, include_hidden=False,
                extra_filter=None):
    if not current_app.elasticsearch:
        return [], 0
    try:
        ids, total = search_page(index, query, page, per_page, fields,
                                 include_hidden, extra_filter)
        if total and not ids:
            ids, total = search_page(index, query, math.ceil(total / per_page),
                                     per_page, fields, include_hidden,
                                     extra_filter)
    except Exception:
        current_app.logger.exception('Elasticsearch search on index %s failed',
                                     index)
        return [], 0
    if not ids:
        return [], 0
    return ids, total
