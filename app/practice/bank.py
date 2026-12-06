"""The question bank the interview falls back on, and the languages it speaks.

Every (skill, level) has three questions in each bank language, one for each
difficulty: the first is a quick question (difficulty 1, a sentence or two
and a 60 second clock), the other two ask for a story. A room whose language
has no bank is asked in English.
"""
from app.practice import LEVELS

DEFAULT_LANGUAGE = 'en'

# Which language a country speaks, as a language code, for the countries
# whose main language is not English. A country not listed has English only.
LANGUAGE_COUNTRIES = {
    'es': 'AR BO CL CO CR CU DO EC ES GT HN MX NI PA PE PR PY SV UY VE',
    'fr': 'BF BJ CD CG CI DJ FR GA GN HT MC MG ML NE SN TG',
    'de': 'AT DE LI',
    'pt': 'AO BR CV GW MZ PT ST TL',
    'it': 'IT SM VA',
    'nl': 'NL SR',
    'ja': 'JP',
    'ko': 'KR',
    'zh': 'CN TW',
    'ru': 'BY RU',
    'uk': 'UA',
    'pl': 'PL',
    'cs': 'CZ',
    'sk': 'SK',
    'hu': 'HU',
    'ro': 'MD RO',
    'bg': 'BG',
    'el': 'CY GR',
    'hr': 'HR',
    'sr': 'RS',
    'sl': 'SI',
    'lt': 'LT',
    'lv': 'LV',
    'et': 'EE',
    'sv': 'SE',
    'da': 'DK',
    'fi': 'FI',
    'no': 'NO',
    'is': 'IS',
    'tr': 'TR',
    'ar': 'AE BH DZ EG IQ JO KW LB LY MA OM QA SA SY TN YE',
    'he': 'IL',
    'fa': 'IR',
    'ur': 'PK',
    'hi': 'IN',
    'bn': 'BD',
    'id': 'ID',
    'ms': 'MY',
    'th': 'TH',
    'vi': 'VN',
    'sw': 'KE TZ',
}
COUNTRY_LANGUAGES = {
    country: language
    for language, countries in LANGUAGE_COUNTRIES.items()
    for country in countries.split()}
LANGUAGE_NAMES = {
    'en': 'English', 'es': 'Spanish', 'fr': 'French', 'de': 'German',
    'pt': 'Portuguese', 'it': 'Italian', 'nl': 'Dutch', 'ja': 'Japanese',
    'ko': 'Korean', 'zh': 'Chinese', 'ru': 'Russian', 'uk': 'Ukrainian',
    'pl': 'Polish', 'cs': 'Czech', 'sk': 'Slovak', 'hu': 'Hungarian',
    'ro': 'Romanian', 'bg': 'Bulgarian', 'el': 'Greek', 'hr': 'Croatian',
    'sr': 'Serbian', 'sl': 'Slovenian', 'lt': 'Lithuanian', 'lv': 'Latvian',
    'et': 'Estonian', 'sv': 'Swedish', 'da': 'Danish', 'fi': 'Finnish',
    'no': 'Norwegian', 'is': 'Icelandic', 'tr': 'Turkish', 'ar': 'Arabic',
    'he': 'Hebrew', 'fa': 'Persian', 'ur': 'Urdu', 'hi': 'Hindi',
    'bn': 'Bengali', 'id': 'Indonesian', 'ms': 'Malay', 'th': 'Thai',
    'vi': 'Vietnamese', 'sw': 'Swahili',
}

# BANK[language][skill][level] = (difficulty 1, difficulty 2, difficulty 3)
BANK = {
    'en': {
        'communication': {
            'junior': (
                'In a sentence or two, how do you make sure you have '
                'understood a task before you start it?',
                'Tell me about a time you had to explain something '
                'complicated to someone who was new to it. How did you '
                'adapt?',
                'Describe a time a misunderstanding with a colleague cost '
                'you time. What did you do to repair it, and what would you '
                'do differently?'),
            'mid': (
                'In a sentence or two, how do you keep a team or a '
                'stakeholder updated on work that is taking longer than '
                'expected?',
                'Tell me about a time you had to give a colleague difficult '
                'feedback. How did you prepare and how did they respond?',
                'Describe a situation where two groups disagreed about '
                'priorities and you had to communicate a trade-off to both. '
                'How did you handle it?'),
            'senior': (
                'In a sentence or two, how do you decide what to leave out '
                'of a message for executives?',
                'Tell me about a time you changed a decision by presenting '
                'your case to people who disagreed. What made it '
                'persuasive?',
                'Describe a time you had to deliver bad news to a senior '
                'stakeholder or a customer. How did you prepare, and what '
                'happened afterwards?'),
        },
        'problem_solving': {
            'junior': (
                'In a sentence or two, what is the first thing you do when '
                'you are stuck on a problem?',
                'Tell me about a problem you solved at work or in your '
                'studies that took more than one attempt. What did you try?',
                'Describe a time you found the cause of a problem that '
                'nobody else could explain. How did you narrow it down?'),
            'mid': (
                'In a sentence or two, how do you decide when to stop '
                'investigating and ask for help?',
                'Tell me about a time you solved a problem with incomplete '
                'information. How did you decide what to do?',
                'Describe a recurring problem you fixed at its root rather '
                'than patching it. How did you prove the cause?'),
            'senior': (
                'In a sentence or two, how do you judge whether a problem '
                'is worth solving at all?',
                'Tell me about a time you had to choose between two '
                'imperfect solutions. How did you weigh the trade-offs?',
                'Describe a complex problem that crossed several teams. How '
                'did you structure the work and keep everyone moving in one '
                'direction?'),
        },
        'teamwork': {
            'junior': (
                'In a sentence or two, what do you do when you finish your '
                'part of a task before the rest of the team?',
                'Tell me about a time you worked with someone whose style '
                'was very different from yours. What did you learn?',
                'Describe a time a team project was going badly. What was '
                'your part in turning it around?'),
            'mid': (
                'In a sentence or two, how do you handle a teammate who '
                'keeps missing their commitments?',
                'Tell me about a disagreement with a teammate that you '
                'resolved. What was at stake and how did you reach '
                'agreement?',
                'Describe a time you had to depend on another team that was '
                'not delivering. What did you do?'),
            'senior': (
                'In a sentence or two, what makes a team trust each other, '
                'in your experience?',
                'Tell me about a time you helped two people in conflict '
                'work together again. What was your approach?',
                'Describe a time a team you were part of lost its way and '
                'you helped it recover. What signs did you notice first?'),
        },
        'leadership': {
            'junior': (
                'In a sentence or two, what does it mean to you to take '
                'ownership of a task?',
                'Tell me about a time you took the initiative without being '
                'asked. What was the result?',
                'Describe a time you helped a colleague get better at '
                'something. How did you go about it?'),
            'mid': (
                'In a sentence or two, how do you make sure a task you '
                'delegate is done well?',
                'Tell me about a time you led a piece of work without '
                'formal authority. How did you get people on board?',
                'Describe a time you had to make an unpopular decision for '
                'your team. How did you explain it?'),
            'senior': (
                'In a sentence or two, how do you decide which decisions to '
                'make yourself and which to hand over?',
                'Tell me about a time you developed someone into a bigger '
                'role. What did you do and what did you learn?',
                'Describe a time you set a direction for a group that was '
                'not united behind it. How did you build commitment?'),
        },
        'technical_depth': {
            'junior': (
                'In a sentence or two, what is the most important tool or '
                'method you use in your work, and why?',
                'Tell me about a piece of work you are proud of. What '
                'technical choices did you make and why?',
                'Describe a time you made a technical mistake. How did you '
                'find it and fix it?'),
            'mid': (
                'In a sentence or two, how do you keep your skills current '
                'in your field?',
                'Tell me about a technical decision you made where there '
                'were several reasonable options. How did you choose?',
                'Describe the most technically demanding thing you have '
                'delivered. Which parts were hardest and how did you get '
                'through them?'),
            'senior': (
                'In a sentence or two, how do you judge the quality of '
                'technical work done by others?',
                'Tell me about a time you reviewed or challenged a '
                'technical approach your team had already settled on. What '
                'happened?',
                'Describe a technical decision you made that you later '
                'regretted. What did it teach you about how you decide '
                'now?'),
        },
        'time_management': {
            'junior': (
                'In a sentence or two, how do you decide what to work on '
                'first when everything seems urgent?',
                'Tell me about a time you had more work than time. What did '
                'you do?',
                'Describe a deadline you missed or nearly missed. What '
                'happened, and what changed afterwards?'),
            'mid': (
                'In a sentence or two, how do you protect time for '
                'important work that is not urgent?',
                'Tell me about a time you had to push back on a request '
                'because of your workload. How did you do it?',
                'Describe a time you had to re-plan a project in the middle '
                'because priorities shifted. How did you decide what to '
                'drop?'),
            'senior': (
                'In a sentence or two, how do you help your team say no to '
                'work that does not matter?',
                'Tell me about a time you managed several competing '
                'priorities across a group. How did you keep them in '
                'balance?',
                'Describe a time an overcommitted team needed you to reset '
                'expectations with stakeholders. How did you go about it?'),
        },
        'adaptability': {
            'junior': (
                'In a sentence or two, how do you go about learning '
                'something new quickly?',
                'Tell me about a time something changed at the last minute. '
                'How did you react?',
                'Describe a time you had to learn a lot in a short time to '
                'do your job. What was your approach?'),
            'mid': (
                'In a sentence or two, how do you react when a plan you '
                'made falls apart?',
                'Tell me about a time you had to change the way you work '
                'because of a new tool, process or manager. How did it go?',
                'Describe a time you took on a role or a task outside your '
                'comfort zone. How did you cope with it?'),
            'senior': (
                'In a sentence or two, how do you help others through a '
                'change they did not choose?',
                'Tell me about a time you had to change your mind about '
                'something important. What convinced you?',
                'Describe a major change in your organisation that you '
                'helped carry out. What went well and what did not?'),
        },
        'customer_focus': {
            'junior': (
                'In a sentence or two, what does good service to a customer '
                'or user look like to you?',
                'Tell me about a time you helped someone who was frustrated '
                'or confused. What did you do?',
                'Describe a time you went beyond what was asked to help a '
                'customer or user. Why did you do it?'),
            'mid': (
                'In a sentence or two, how do you find out what a customer '
                'or user really needs?',
                'Tell me about a time a customer\'s request conflicted with '
                'what was practical for your team. How did you handle it?',
                'Describe a time you used feedback from customers or users '
                'to change what you were doing. What was the result?'),
            'senior': (
                'In a sentence or two, how do you keep a whole team close '
                'to the people it serves?',
                'Tell me about a time you had to balance the needs of an '
                'important customer against the long-term interest of your '
                'organisation. What did you decide?',
                'Describe a time you lost the trust of a customer or '
                'stakeholder and had to win it back. How did you do it?'),
        },
    },
    'es': {
        'communication': {
            'junior': (
                'En una o dos frases, ¿cómo te aseguras de haber entendido '
                'una tarea antes de empezarla?',
                'Cuéntame alguna vez en que tuviste que explicar algo '
                'complicado a alguien que era nuevo en el tema. ¿Cómo lo '
                'adaptaste?',
                'Describe una ocasión en que un malentendido con un '
                'compañero te hizo perder tiempo. ¿Qué hiciste para '
                'repararlo y qué harías distinto?'),
            'mid': (
                'En una o dos frases, ¿cómo mantienes informado a tu equipo '
                'o a un interesado cuando un trabajo se está alargando más '
                'de lo previsto?',
                'Cuéntame alguna vez en que tuviste que dar una opinión '
                'difícil a un compañero. ¿Cómo te preparaste y cómo '
                'reaccionó?',
                'Describe una situación en la que dos grupos discrepaban '
                'sobre las prioridades y tuviste que comunicar una '
                'concesión a ambos. ¿Cómo lo manejaste?'),
            'senior': (
                'En una o dos frases, ¿cómo decides qué dejar fuera de un '
                'mensaje dirigido a la dirección?',
                'Cuéntame alguna vez en que cambiaste una decisión '
                'defendiendo tu postura ante personas que no estaban de '
                'acuerdo. ¿Qué la hizo convincente?',
                'Describe una ocasión en que tuviste que dar una mala '
                'noticia a un cliente o a un directivo. ¿Cómo te preparaste '
                'y qué pasó después?'),
        },
        'problem_solving': {
            'junior': (
                'En una o dos frases, ¿qué es lo primero que haces cuando '
                'te quedas atascado con un problema?',
                'Cuéntame un problema que resolviste en el trabajo o en tus '
                'estudios y que requirió más de un intento. ¿Qué probaste?',
                'Describe una ocasión en que encontraste la causa de un '
                'problema que nadie lograba explicar. ¿Cómo lo fuiste '
                'acotando?'),
            'mid': (
                'En una o dos frases, ¿cómo decides cuándo dejar de '
                'investigar y pedir ayuda?',
                'Cuéntame alguna vez en que resolviste un problema con '
                'información incompleta. ¿Cómo decidiste qué hacer?',
                'Describe un problema recurrente que arreglaste de raíz en '
                'lugar de ponerle un parche. ¿Cómo demostraste la causa?'),
            'senior': (
                'En una o dos frases, ¿cómo juzgas si un problema merece '
                'ser resuelto?',
                'Cuéntame alguna vez en que tuviste que elegir entre dos '
                'soluciones imperfectas. ¿Cómo sopesaste los pros y los '
                'contras?',
                'Describe un problema complejo que afectaba a varios '
                'equipos. ¿Cómo estructuraste el trabajo y mantuviste a '
                'todos avanzando en la misma dirección?'),
        },
        'teamwork': {
            'junior': (
                'En una o dos frases, ¿qué haces cuando terminas tu parte '
                'de una tarea antes que el resto del equipo?',
                'Cuéntame alguna vez en que trabajaste con alguien cuyo '
                'estilo era muy distinto al tuyo. ¿Qué aprendiste?',
                'Describe una ocasión en que un proyecto de equipo iba mal. '
                '¿Qué papel tuviste para darle la vuelta?'),
            'mid': (
                'En una o dos frases, ¿cómo manejas a un compañero que '
                'incumple una y otra vez sus compromisos?',
                'Cuéntame un desacuerdo con un compañero que lograste '
                'resolver. ¿Qué estaba en juego y cómo llegaron a un '
                'acuerdo?',
                'Describe una ocasión en que dependías de otro equipo que '
                'no estaba cumpliendo. ¿Qué hiciste?'),
            'senior': (
                'En una o dos frases, ¿qué hace que los miembros de un '
                'equipo confíen unos en otros, según tu experiencia?',
                'Cuéntame alguna vez en que ayudaste a dos personas '
                'enfrentadas a volver a trabajar juntas. ¿Cuál fue tu '
                'enfoque?',
                'Describe una ocasión en que un equipo del que formabas '
                'parte perdió el rumbo y ayudaste a recuperarlo. ¿Qué '
                'señales notaste primero?'),
        },
        'leadership': {
            'junior': (
                'En una o dos frases, ¿qué significa para ti asumir la '
                'responsabilidad de una tarea?',
                'Cuéntame alguna vez en que tomaste la iniciativa sin que '
                'te lo pidieran. ¿Cuál fue el resultado?',
                'Describe una ocasión en que ayudaste a un compañero a '
                'mejorar en algo. ¿Cómo lo hiciste?'),
            'mid': (
                'En una o dos frases, ¿cómo te aseguras de que una tarea '
                'que delegas se haga bien?',
                'Cuéntame alguna vez en que lideraste un trabajo sin tener '
                'autoridad formal. ¿Cómo lograste el apoyo de la gente?',
                'Describe una ocasión en que tuviste que tomar una decisión '
                'impopular para tu equipo. ¿Cómo la explicaste?'),
            'senior': (
                'En una o dos frases, ¿cómo decides qué decisiones tomas tú '
                'y cuáles delegas?',
                'Cuéntame alguna vez en que preparaste a alguien para '
                'asumir un puesto mayor. ¿Qué hiciste y qué aprendiste?',
                'Describe una ocasión en que marcaste una dirección a un '
                'grupo que no estaba unido en torno a ella. ¿Cómo generaste '
                'compromiso?'),
        },
        'technical_depth': {
            'junior': (
                'En una o dos frases, ¿cuál es la herramienta o el método '
                'más importante que usas en tu trabajo y por qué?',
                'Cuéntame un trabajo del que estés orgulloso. ¿Qué '
                'decisiones técnicas tomaste y por qué?',
                'Describe una ocasión en que cometiste un error técnico. '
                '¿Cómo lo descubriste y lo corregiste?'),
            'mid': (
                'En una o dos frases, ¿cómo mantienes actualizadas tus '
                'habilidades en tu campo?',
                'Cuéntame una decisión técnica en la que había varias '
                'opciones razonables. ¿Cómo elegiste?',
                'Describe lo más exigente técnicamente que has entregado. '
                '¿Qué partes fueron las más difíciles y cómo las '
                'superaste?'),
            'senior': (
                'En una o dos frases, ¿cómo juzgas la calidad del trabajo '
                'técnico de otras personas?',
                'Cuéntame alguna vez en que revisaste o cuestionaste un '
                'enfoque técnico que tu equipo ya había acordado. ¿Qué '
                'pasó?',
                'Describe una decisión técnica que tomaste y de la que '
                'luego te arrepentiste. ¿Qué te enseñó sobre cómo decides '
                'ahora?'),
        },
        'time_management': {
            'junior': (
                'En una o dos frases, ¿cómo decides qué hacer primero '
                'cuando todo parece urgente?',
                'Cuéntame alguna vez en que tenías más trabajo que tiempo. '
                '¿Qué hiciste?',
                'Describe una fecha límite que incumpliste o estuviste a '
                'punto de incumplir. ¿Qué pasó y qué cambió después?'),
            'mid': (
                'En una o dos frases, ¿cómo proteges tiempo para el trabajo '
                'importante que no es urgente?',
                'Cuéntame alguna vez en que tuviste que rechazar una '
                'petición por tu carga de trabajo. ¿Cómo lo hiciste?',
                'Describe una ocasión en que tuviste que replanificar un '
                'proyecto a mitad de camino porque cambiaron las '
                'prioridades. ¿Cómo decidiste qué descartar?'),
            'senior': (
                'En una o dos frases, ¿cómo ayudas a tu equipo a decir que '
                'no al trabajo que no importa?',
                'Cuéntame alguna vez en que gestionaste varias prioridades '
                'en conflicto entre un grupo de personas. ¿Cómo las '
                'mantuviste en equilibrio?',
                'Describe una ocasión en que un equipo sobrecargado '
                'necesitó que renegociaras las expectativas con los '
                'interesados. ¿Cómo lo hiciste?'),
        },
        'adaptability': {
            'junior': (
                'En una o dos frases, ¿cómo aprendes algo nuevo con '
                'rapidez?',
                'Cuéntame alguna vez en que algo cambió en el último '
                'momento. ¿Cómo reaccionaste?',
                'Describe una ocasión en que tuviste que aprender mucho en '
                'poco tiempo para hacer tu trabajo. ¿Cuál fue tu enfoque?'),
            'mid': (
                'En una o dos frases, ¿cómo reaccionas cuando un plan que '
                'hiciste se viene abajo?',
                'Cuéntame alguna vez en que tuviste que cambiar tu forma de '
                'trabajar por una herramienta, un proceso o un jefe nuevos. '
                '¿Cómo fue?',
                'Describe una ocasión en que asumiste un puesto o una tarea '
                'fuera de tu zona de confort. ¿Cómo lo llevaste?'),
            'senior': (
                'En una o dos frases, ¿cómo ayudas a los demás a afrontar '
                'un cambio que no eligieron?',
                'Cuéntame alguna vez en que tuviste que cambiar de opinión '
                'sobre algo importante. ¿Qué te convenció?',
                'Describe un cambio importante en tu organización que '
                'ayudaste a poner en marcha. ¿Qué salió bien y qué no?'),
        },
        'customer_focus': {
            'junior': (
                'En una o dos frases, ¿cómo es para ti un buen servicio a '
                'un cliente o usuario?',
                'Cuéntame alguna vez en que ayudaste a alguien que estaba '
                'frustrado o confundido. ¿Qué hiciste?',
                'Describe una ocasión en que fuiste más allá de lo pedido '
                'para ayudar a un cliente o usuario. ¿Por qué lo hiciste?'),
            'mid': (
                'En una o dos frases, ¿cómo descubres lo que un cliente o '
                'usuario realmente necesita?',
                'Cuéntame alguna vez en que la petición de un cliente '
                'chocaba con lo que era viable para tu equipo. ¿Cómo lo '
                'resolviste?',
                'Describe una ocasión en que usaste la opinión de clientes '
                'o usuarios para cambiar lo que hacías. ¿Cuál fue el '
                'resultado?'),
            'senior': (
                'En una o dos frases, ¿cómo mantienes a todo un equipo '
                'cerca de las personas a las que sirve?',
                'Cuéntame alguna vez en que tuviste que equilibrar las '
                'necesidades de un cliente importante con el interés a '
                'largo plazo de tu organización. ¿Qué decidiste?',
                'Describe una ocasión en que perdiste la confianza de un '
                'cliente o de un interesado y tuviste que recuperarla. '
                '¿Cómo lo hiciste?'),
        },
    },
}


def language_name(language):
    """The name of a language code, as a prompt or a menu says it."""
    return LANGUAGE_NAMES.get(language, language)


def bank_language(language):
    """The language the bank answers in for `language`: the same one when
    the bank has it, English otherwise."""
    return language if language in BANK else DEFAULT_LANGUAGE


def candidates(skill, level, difficulty, language):
    """Every bank question of `skill` in the order it is worth asking at
    `level` and `difficulty`: the questions of the level first, nearest
    difficulty first, then those of the nearest other levels."""
    by_level = BANK[bank_language(language)][skill]
    levels = sorted(LEVELS, key=lambda other: (
        abs(LEVELS.index(other) - LEVELS.index(level)), other != level))
    found = []
    for other in levels:
        order = sorted(range(1, 4), key=lambda each: (
            abs(each - difficulty), each))
        found.extend(by_level[other][each - 1] for each in order)
    return found


def question(skill, level, difficulty, language, asked=()):
    """A bank question for the plan entry: the best one `asked` does not
    hold yet. When a room has asked them all, the best one again."""
    found = candidates(skill, level, difficulty, language)
    for text in found:
        if text not in asked:
            return text
    return found[0]
