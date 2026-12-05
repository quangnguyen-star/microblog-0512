FROM python:3.12-slim

COPY requirements.txt requirements.txt
RUN pip install -r requirements.txt
RUN pip install gunicorn pymysql cryptography

COPY app app
COPY migrations migrations
COPY microblog.py config.py boot.sh seed.py ./
RUN chmod a+x boot.sh

ENV FLASK_APP=microblog.py
ENV LOG_TO_STDOUT=1
RUN flask translate compile

EXPOSE 5000
ENTRYPOINT ["./boot.sh"]
