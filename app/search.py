import math
from flask import current_app


def add_to_index(index, model):
    if not current_app.elasticsearch:
        return
    payload = {}
    for field in model.__searchable__:
        payload[field] = getattr(model, field)
    if hasattr(model, 'hidden'):
        payload['hidden'] = bool(model.hidden)
    current_app.elasticsearch.index(index=index, id=model.id, document=payload)


def remove_from_index(index, model):
    if not current_app.elasticsearch:
        return
    current_app.elasticsearch.delete(index=index, id=model.id)


def search_page(index, query, page, per_page, fields, include_hidden):
    body = {'multi_match': {'query': query, 'fields': fields}}
    if not include_hidden:
        body = {'bool': {'must': [body],
                         'must_not': [{'term': {'hidden': True}}]}}
    search = current_app.elasticsearch.search(
        index=index, query=body, from_=(page - 1) * per_page, size=per_page)
    ids = [int(hit['_id']) for hit in search['hits']['hits']]
    return ids, search['hits']['total']['value']


def query_index(index, query, page, per_page, fields, include_hidden=False):
    if not current_app.elasticsearch:
        return [], 0
    try:
        ids, total = search_page(index, query, page, per_page, fields,
                                 include_hidden)
        if total and not ids:
            ids, total = search_page(index, query, math.ceil(total / per_page),
                                     per_page, fields, include_hidden)
    except Exception:
        current_app.logger.exception('Elasticsearch search on index %s failed',
                                     index)
        return [], 0
    if not ids:
        return [], 0
    return ids, total
