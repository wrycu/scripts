import httpx
from bs4 import BeautifulSoup
from configparser import ConfigParser
from datetime import datetime
from pathlib import Path
from slack_sdk import WebClient

# Resolved from this file rather than the cwd, so the listener can be started
# from anywhere (systemd, a container, the repo root).
CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.ini"


def load_config():
    """Read config.ini. Raises if it is missing, rather than silently yielding
    an empty config and failing later on a confusing KeyError."""
    config_obj = ConfigParser()
    if not config_obj.read(CONFIG_PATH):
        raise RuntimeError(f"config file not found: {CONFIG_PATH}")
    return config_obj


def slack_dm():
    """Open (or reuse) the DM channel with the configured user.

    Returns (WebClient, channel_id).
    """
    config_obj = load_config()
    client = WebClient(config_obj.get("media_tracker", "slack_bot_user_oauth_token"))
    response = client.conversations_open(
        users=config_obj.get("media_tracker", "slack_user_id"),
    )
    return client, response.data["channel"]["id"]


# Jellyfin events that mean something was watched. One viewing can fire several:
# Scrobble at 90%, then Stop at the end. Play, Pause, Progress etc. do not count.
WATCHED_EVENTS = ("Stop", "Scrobble", "MarkPlayed")


def normalize_media_type(media_type):
    """YamTracker calls a show "tv". Buttons sent by older versions say "series"."""
    return "tv" if media_type == "series" else media_type


class YamTracker:
    def __init__(self, username, password, url):
        self.username = username
        self.password = password
        self.url = url
        self.csrf_token = None
        self.csrf_middleware_token = None
        self.session_id = None
        self.headers = {}
        self.cookies = {}

    @staticmethod
    def extract_csrf_middleware_token(reply_text):
        soup = BeautifulSoup(reply_text, "html.parser")
        return soup.find("input", {"name": "csrfmiddlewaretoken"}).get("value")

    def login(self):
        # get initial CSRF token
        reply = httpx.get(f"{self.url}/accounts/login/")
        self.csrf_token = reply.cookies["csrftoken"]
        self.csrf_middleware_token = self.extract_csrf_middleware_token(reply.text)

        reply = httpx.post(
            f"{self.url}/accounts/login/",
            data={
                "csrfmiddlewaretoken": self.csrf_middleware_token,
                "login": self.username,
                "password": self.password,
                "next": "/",
            },
            cookies={
                "csrftoken": self.csrf_token,
            },
            headers={
                "Referer": f"{self.url}/accounts/login/"
            },
        )
        self.session_id = reply.cookies["sessionid"]
        self.cookies = {
            "csrftoken": self.csrf_token,
            "sessionid": self.session_id,
        }

        reply = httpx.get(
            f"{self.url}/",
            cookies=self.cookies,
        )
        self.csrf_middleware_token = self.extract_csrf_middleware_token(reply.text)

        print(reply.status_code)

    def existing_entry(self, media_id, media_type):
        """The id, status and notes of an entry YamTracker already has, or None.
        Read from the edit form its web UI shows, as there is no API for this."""
        reply = httpx.get(
            f"{self.url}/track_modal/tmdb/{media_type}/{media_id}",
            params={"return_url": "/"},
            cookies=self.cookies,
            timeout=30,
        )
        reply.raise_for_status()
        soup = BeautifulSoup(reply.text, "html.parser")
        instance_id = soup.find("input", {"name": "instance_id"}).get("value")
        if not instance_id:
            return None
        return {
            "instance_id": instance_id,
            "status": soup.select_one("select[name=status] option[selected]")["value"],
            "notes": soup.find("textarea", {"name": "notes"}).text.strip(),
        }

    def rate_media(self, media_id, media_type, rating):
        data = {
            "csrfmiddlewaretoken": self.csrf_middleware_token,
            "media_type": media_type,
            "source": "tmdb",
            "media_id": media_id,
            "score": int(rating) * 2,
            "notes": "rating submitted via Slack",
        }
        if media_type == "tv":
            # A show can only be tracked once, so update it if it is there, leaving
            # its status and notes alone. Never send "Completed" for a new one:
            # that marks every episode as watched.
            data["status"] = "In progress"
            data.update(self.existing_entry(media_id, media_type) or {})
        else:
            data.update({
                "repeats": 0,
                "status": "Completed",
                "start_date": str(datetime.today().date()),
                "end_date": str(datetime.today().date()),
            })
        reply = httpx.post(
            f"{self.url}/media_save",
            data=data,
            cookies=self.cookies,
            headers={
                "Referer": f"{self.url}/"
            },
            #follow_redirects=True,
            timeout=30,
        )
        # Success is a redirect, which raise_for_status() would treat as an error.
        if reply.is_error:
            raise RuntimeError(f"YamTracker returned {reply.status_code} saving the rating")


def rate_media(media_id, media_type, rating):
    config_obj = load_config()
    conf = {
        "user": config_obj.get("media_tracker", "username"),
        "password": config_obj.get("media_tracker", "password"),
        "URL": config_obj.get("media_tracker", "URL"),
    }
    tracker = YamTracker(
        username=conf['user'],
        password=conf['password'],
        url=conf['URL'],
    )
    tracker.login()
    tracker.rate_media(media_id, media_type, rating)

def setup_tracker(conf):
    tracker = YamTracker(
        username=conf['user'],
        password=conf['password'],
        url=conf['URL'],
    )
    tracker.login()
    # top gun
    #tracker.rate_media(361743, "movie" 5)
    # 3 body problem
    tracker.rate_media(108545, "tv", 4)

def extract_media_from_event(event_json):
    if event_json['Event'] not in WATCHED_EVENTS:
        print(f"Disregarding event of type {event_json['Event']}")
        return
    if event_json['Event'] == 'Stop' and not event_json['Item']['UserData']['Played']:
        print(f"Disregarding non-finished playback event of type {event_json['Event']}")
        return
    if event_json['Item']['Type'] == "Movie":
        media_type = "movie"
        media_id = event_json['Item']['ProviderIds']['Tmdb']
        media_name = event_json['Item']['Name']
    elif "Series" in event_json.keys():
        media_type = "tv"
        media_id = event_json['Series']['ProviderIds']['Tmdb']
        media_name = event_json['Series']['Name']
    else:
        print("Single episode or other unknown watch event")
        return
    return {
        "type": media_type,
        "id": media_id,
        "name": media_name,
    }

def query_user(media_id, media_type, media_name):
    client, dm_channel = slack_dm()

    question = f"I see you finished {media_name}. How'd you like it?"
    buttons = [
        {
            "type": "button",
            "text": {
                "type": "plain_text",
                "text": "1",
                "emoji": True
            },
            "style": "danger",
            "value": f"jellyfin.1.{media_id}.{media_type}"
        },
        {
            "type": "button",
            "text": {
                "type": "plain_text",
                "text": "2",
                "emoji": True
            },
            "value": f"jellyfin.2.{media_id}.{media_type}"
        },
        {
            "type": "button",
            "text": {
                "type": "plain_text",
                "text": "3",
                "emoji": True
            },
            "value": f"jellyfin.3.{media_id}.{media_type}"
        },
        {
            "type": "button",
            "text": {
                "type": "plain_text",
                "text": "4",
                "emoji": True
            },
            "value": f"jellyfin.4.{media_id}.{media_type}"
        },
        {
            "type": "button",
            "text": {
                "type": "plain_text",
                "text": "5",
                "emoji": True
            },
            "style": "primary",
            "value": f"jellyfin.5.{media_id}.{media_type}",
        }
    ]

    client.chat_postMessage(
        channel=dm_channel,
        text=question,
        blocks=[
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": question
                }
            },
            {
                "type": "actions",
                "block_id": "question_block",
                "elements": buttons
            }
        ]
    )

def update_prompt(payload, note, *, keep_buttons=False):
    """Edit the clicked prompt in place: the original question plus `note`.
    Its buttons are removed unless `keep_buttons` is set."""
    client = WebClient(load_config().get("media_tracker", "slack_bot_user_oauth_token"))
    content = f"{payload['message']['text']}\n{note}"
    blocks = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": content
            }
        },
    ]
    if keep_buttons:
        blocks += [b for b in payload["message"]["blocks"] if b["type"] == "actions"]
    client.chat_update(
        channel=payload["container"]["channel_id"],
        ts=payload["container"]["message_ts"],
        text=content,
        blocks=blocks,
    )
