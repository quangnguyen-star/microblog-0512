import requests
from flask import current_app
from flask_babel import _

UPSTREAM_TIMEOUT_SECONDS = 10


def translate(text, source_language, dest_language):
    if 'MS_TRANSLATOR_KEY' not in current_app.config or \
            not current_app.config['MS_TRANSLATOR_KEY']:
        return _('Error: the translation service is not configured.')
    auth = {
        'Ocp-Apim-Subscription-Key': current_app.config['MS_TRANSLATOR_KEY'],
        'Ocp-Apim-Subscription-Region': 'westus'
    }
    try:
        r = requests.post(
            current_app.config['MS_TRANSLATOR_URL'] + '/translate',
            params={'api-version': '3.0', 'from': source_language,
                    'to': dest_language},
            headers=auth, json=[{'Text': text}],
            timeout=UPSTREAM_TIMEOUT_SECONDS)
        if r.status_code != 200:
            return _('Error: the translation service failed.')
        return r.json()[0]['translations'][0]['text']
    except (requests.RequestException, ValueError, LookupError, TypeError):
        return _('Error: the translation service failed.')
