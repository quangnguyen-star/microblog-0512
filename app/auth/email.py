from flask import render_template, current_app
from flask_babel import _
from app.email import send_email


def describe_duration(seconds):
    if seconds >= 3600 and seconds % 3600 == 0:
        count, unit = seconds // 3600, 'hour'
    elif seconds >= 60:
        count, unit = seconds // 60, 'minute'
    else:
        count, unit = seconds, 'second'
    return f'{count} {unit}' if count == 1 else f'{count} {unit}s'


def send_password_reset_email(user):
    expires_in = current_app.config['RESET_PASSWORD_TOKEN_EXPIRES']
    token = user.get_reset_password_token(expires_in=expires_in)
    valid_for = describe_duration(expires_in)
    send_email(_('[Microblog] Reset Your Password'),
               sender=current_app.config['ADMINS'][0],
               recipients=[user.email],
               text_body=render_template('email/reset_password.txt',
                                         user=user, token=token,
                                         valid_for=valid_for),
               html_body=render_template('email/reset_password.html',
                                         user=user, token=token,
                                         valid_for=valid_for))
