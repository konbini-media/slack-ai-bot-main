from flask import Flask, request, jsonify
from googleapiclient.http import MediaIoBaseUpload
from threading import Thread
import os
import slack_sdk
from slack_sdk.signature import SignatureVerifier
from slack_sdk.errors import SlackApiError
from dotenv import load_dotenv
import time
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from google.oauth2 import service_account
from googleapiclient.http import MediaIoBaseDownload
import re
import io
from langchain_openai import ChatOpenAI
from langchain_core.prompts import PipelinePromptTemplate, PromptTemplate

import ssl
from googleapiclient.errors import HttpError

load_dotenv()

app = Flask(__name__)

SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN")
SLACK_SIGNING_SECRET = os.getenv("SLACK_SIGNING_SECRET")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

signature_verifier = SignatureVerifier(SLACK_SIGNING_SECRET)
client = slack_sdk.WebClient(token=SLACK_BOT_TOKEN)
llm_chatgpt = ChatOpenAI(model="gpt-4.1", api_key=OPENAI_API_KEY)

BOT_USER_ID = None

credentials = service_account.Credentials.from_service_account_file(
    "/secrets/sa-assistant-journaliste", scopes=["https://www.googleapis.com/auth/cloud-platform"],
)
# credentials = service_account.Credentials.from_service_account_file(
#     "secrets/sa-assistant-journaliste.json", scopes=["https://www.googleapis.com/auth/cloud-platform"],
# )
service = build("drive", "v3", credentials=credentials.with_scopes(['https://www.googleapis.com/auth/drive']))

def initialize_bot_user_id():
    """Récupère et stocke l'ID de l'utilisateur du bot."""
    global BOT_USER_ID
    try:
        response = client.auth_test()
        BOT_USER_ID = response["user_id"]
        print(f"Bot User ID initialisé : {BOT_USER_ID}")
    except SlackApiError as e:
        print(f"Erreur lors de la récupération du Bot User ID : {e.response['error']}")
        # Gérer l'erreur comme il convient (ex: arrêter l'app si critique)

# Appeler l'initialisation au démarrage de l'application
initialize_bot_user_id()

update_article_prompt_template = ("""
Voici un article que j’aimerais modifier de manière précise. Ne change aucune information de fond, n’invente rien, et conserve le ton journalistique d’origine. Applique uniquement les modifications demandées ci-dessous, sans altérer le sens général du texte.

# Règles strictes à suivre :
- Ne pas ajouter de faits ou de citations non présents dans l’article d’origine.
- Ne pas modifier les chiffres, noms propres, ou événements rapportés.
- Ne pas modifier le ton global (ex : rester neutre, informatif, etc.).
- Ne pas modifier le formattage
                                  
# Article à modifier :
{article}

# Instructions d’édition :
{instruction}
""")

update_article_prompt = PromptTemplate.from_template(update_article_prompt_template)

def update_article(llm, article, instruction):
    print('Final correction...')
    messages = update_article_prompt.invoke({"article": article, "instruction": instruction})
    response = llm.invoke(messages)
    return response

def has_reaction(channel_id, timestamp, emoji_name, user_id_to_check):
    """Vérifie si un message spécifique a une réaction donnée par un utilisateur spécifique."""
    try:
        response = client.reactions_get(channel=channel_id, timestamp=timestamp, full=True)
        if response["ok"] and response.get("message") and response["message"].get("reactions"):
            for reaction in response["message"]["reactions"]:
                if reaction["name"] == emoji_name and user_id_to_check in reaction["users"]:
                    return True
    except SlackApiError as e:
        # Si l'erreur est 'message_not_found' ou 'no_reaction', ce n'est pas critique pour cette fonction.
        if e.response["error"] not in ["message_not_found", "no_reaction"]:
            print(f"Erreur API Slack en vérifiant la réaction {emoji_name} sur {channel_id}:{timestamp}: {e.response['error']}")
    return False

def post_slack_msg(msg, channel_id, thread_ts):
    # The channel ID or name where you want to send the message
    # channel_id = "test-data-bot"
    channel_id = "ia-assistant-journaliste"    

    try:
        # Use the chat.postMessage method to send a message to the channel
        response = client.chat_postMessage(channel=channel_id, text=msg, thread_ts=thread_ts, unfurl_links=False, unfurl_media=False)
        print("Message sent successfully!")
    except SlackApiError as e:
        # Error handling in case the message fails to send
        print(f"Error sending message: {e}")

# def get_drive_txt_content(file_id):
#     # Préparer un flux mémoire pour stocker le contenu
#     file_metadata = service.files().get(fileId=file_id, fields="name").execute()
#     file_name = file_metadata.get("name")
#     request = service.files().get_media(fileId=file_id)
#     buffer = io.BytesIO()
#     downloader = MediaIoBaseDownload(buffer, request)

#     # Télécharger le contenu en mémoire
#     try:
#         done = False
#         while not done:
#             status, done = downloader.next_chunk()

#         # Convertir le contenu binaire en chaîne de caractères
#         buffer.seek(0)
#         texte = buffer.read().decode("utf-8")

#         # print("Contenu du fichier :")
#         # print(texte)
#         return texte,file_name
#     except Exception as e:
#         print(f"Une erreur s'est produite : {e}")
#         return False,False

def get_drive_txt_content(file_id, max_retries=3):
    for attempt in range(max_retries):
        try:
            # Récupérer le nom du fichier
            file_metadata = service.files().get(fileId=file_id, fields="name").execute()
            file_name = file_metadata.get("name")

            # Préparer la requête de téléchargement
            request = service.files().get_media(fileId=file_id)
            buffer = io.BytesIO()
            downloader = MediaIoBaseDownload(buffer, request)

            done = False
            while not done:
                status, done = downloader.next_chunk()

            buffer.seek(0)
            texte = buffer.read().decode("utf-8")

            return texte, file_name

        except (ssl.SSLError, HttpError, Exception) as e:
            print(f"[Tentative {attempt+1}/{max_retries}] Erreur : {e}")
            time.sleep(2)  # délai avant nouvelle tentative

    print("Échec après plusieurs tentatives.")
    return False, False

    
def extraire_id_google_drive(message):
    # Regex pour matcher les liens de type https://drive.google.com/file/d/ID/
    pattern = r"https?://drive\.google\.com/file/d/([a-zA-Z0-9_-]+)"
    match = re.search(pattern, message)
    if match:
        return match.group(1)
    return None


@app.route("/", methods=["GET"])
def index():
    return "Slack bot is running"

@app.route("/slack/events", methods=["POST"])
def slack_events():
    if not signature_verifier.is_valid_request(request.get_data(), request.headers):
        return "Invalid request signature", 403

    event_data = request.json

    # URL verification (première configuration avec Slack)
    if "challenge" in event_data:
        return jsonify({"challenge": event_data["challenge"]})

    if "event" in event_data:
        event = event_data["event"]

        # Vérifier mention du bot
        if event.get("type") == "app_mention":
            print('---------------------- START')
            Thread(target = bot_task, args=(event,)).start()

    return "", 200

def bot_task(event):
    channel_id = event.get("channel")
    user_who_mentioned = event.get("user")
    mention_ts = event.get("ts") # Timestamp du message de mention
    thread_ts = event.get("thread_ts") # Timestamp du message parent du thread (s'il existe)

    if user_who_mentioned == BOT_USER_ID:
        print('Bot Msg')
        return False
    # Récupérer le texte du message où le bot a été mentionné
    mention_message_text = event.get("text", "") # Texte du message de mention
    print(f"Message de mention brut de {user_who_mentioned}: '{mention_message_text}'")

    # On ne traite que les mentions dans un thread
    if thread_ts:
        try:
            # 1. Récupérer le message parent du thread
            # conversartions_replies avec limit=1 et ts=thread_ts renvoie le message parent
            parent_message_response = client.conversations_replies(
                channel=channel_id,
                ts=thread_ts,
                inclusive=True, # Pour s'assurer que le message parent est inclus s'il y a déjà des réponses
                limit=1
            )

            if parent_message_response["ok"] and parent_message_response["messages"]:
                parent_msg = parent_message_response["messages"][0]
                parent_msg_author_id = parent_msg.get("user") or parent_msg.get("bot_id") # Les messages de bot peuvent avoir 'user' ou 'bot_id'
                parent_msg_ts = parent_msg.get("ts") # Timestamp du message parent


                # 2. Vérifier si le bot est l'auteur du message parent
                if parent_msg_author_id == BOT_USER_ID:
                    print(f"Bot mentionné par {user_who_mentioned} dans un thread (parent: {thread_ts}) dont IL est l'auteur.")

                    # Condition 2: Le message parent a-t-il déjà l'emoji sablier (par NOUS) ?
                    if has_reaction(channel_id, parent_msg_ts, "hourglass_flowing_sand", BOT_USER_ID):
                        print(f"Le message parent {parent_msg_ts} a déjà un :hourglass_flowing_sand:. Traitement en cours ou bloqué. Réaction avec :x: sur la mention.")
                        try:
                            client.reactions_add(
                                channel=channel_id,
                                name="x",
                                timestamp=mention_ts # Réagir au message de mention
                            )
                            print(f'add :x: to {mention_ts}')
                        except SlackApiError as e_react:
                            print(f"Erreur en ajoutant :x: à la mention: {e_react.response['error']}")
                        return "", 200 # Acquitter l'événement, on ne traite pas plus loin


                    # Réagir Sablier sur le message du thread
                    client.reactions_add(
                        channel=channel_id,
                        name="hourglass_flowing_sand",
                        timestamp=parent_msg_ts # Timestamp du message parent
                    )
                    # Réagir avec un emoji sur le message de mention
                    client.reactions_add(
                        channel=channel_id,
                        name="eyes", # nom de l'emoji
                        timestamp=mention_ts # Réagir au message de mention, pas au parent
                    )


                    # 3. Récupérer le dernier message du bot dans CE thread
                    latest_bot_message_text = parent_msg.get("text", "") # Par défaut, le message parent

                    # Récupérer tous les messages du thread
                    thread_replies_response = client.conversations_replies(
                        channel=channel_id,
                        ts=thread_ts # ts du message parent pour obtenir tout le thread
                    )

                    if thread_replies_response["ok"]:
                        # Parcourir les messages du thread en ordre inverse (du plus récent au plus ancien)
                        for message in reversed(thread_replies_response["messages"]):
                            message_author_id = message.get("user") or message.get("bot_id")
                            if message_author_id == BOT_USER_ID:
                                latest_bot_message_text = message.get("text", "")
                                break # On a trouvé le plus récent
                        
                        print(f"Contenu du dernier message du bot dans ce thread : '{latest_bot_message_text}'")
                        # ----- ICI, VOTRE LOGIQUE DE TRAITEMENT -----
                        # Simuler un traitement long
                        # time.sleep(2)
                        fichier_id = extraire_id_google_drive(latest_bot_message_text)
                        article_content,file_name = get_drive_txt_content(fichier_id)
                        print(f"l'id du fichier text est : {fichier_id}")

                        if not article_content:
                            print('probleme')
                            client.reactions_remove(
                                channel=channel_id,
                                name="hourglass_flowing_sand",
                                timestamp=parent_msg_ts # Timestamp du message parent
                            )

                            client.reactions_add(
                                channel=channel_id,
                                name="x",
                                timestamp=mention_ts # Réagir au message de mention
                            )
                            print(f'add :x: to {mention_ts}')

                            raise

                        updated_article = update_article(llm_chatgpt, article_content, mention_message_text)
                        file_content = updated_article.content
                        # file_stream = io.StringIO(file_content)
                        file_stream = io.BytesIO(file_content.encode("utf-8"))
                        media = MediaIoBaseUpload(file_stream, mimetype='text/plain')
                        # Métadonnées du fichier
                        file_metadata = {
                            'name': f"new_{file_name}",
                            'parents': ['1LNFLTmdpw1PaUHiBcAkxIEwVGqHRXL-y']
                        }

                        # print(file_content)

                        # Upload sans écrire sur le disque
                        file = service.files().create(
                            body=file_metadata,
                            media_body=media,
                            fields='id'
                        ).execute()

                        message = f"""
Voici une nouvelle version de l'article :
https://drive.google.com/file/d/{file['id']}
"""

                        post_slack_msg(message, channel_id, thread_ts)
                        print("Fin de la logique de traitement principale.")
                        # ---------------------------------------------

                        # C. Supprimer la réaction sablier du message original du thread
                        client.reactions_remove(
                            channel=channel_id,
                            name="hourglass_flowing_sand",
                            timestamp=parent_msg_ts # Timestamp du message parent
                        )
                        print(f"Sablier retiré de {parent_msg_ts}.")

                    else:
                        print(f"Erreur en récupérant les messages du thread: {thread_replies_response['error']}")
                else:
                    print(f"Bot mentionné dans un thread (parent: {thread_ts}), mais il n'est pas l'auteur du message parent (auteur: {parent_msg_author_id}). Mention ignorée.")
            else:
                print(f"Impossible de récupérer le message parent du thread {thread_ts}. Erreur: {parent_message_response.get('error')}")

        except SlackApiError as e:
            print(f"Erreur API Slack: {e.response['error']}")
            client.reactions_add(
                channel=channel_id,
                name="x",
                timestamp=mention_ts # Réagir au message de mention
            )
            print(f'add :x: to {mention_ts}')
    else:
        print(f"Bot mentionné par {user_who_mentioned} hors d'un thread. Mention ignorée.")



# if __name__ == "__main__":
#    # Assurez-vous que BOT_USER_ID est initialisé avant de démarrer l'app
#    if not BOT_USER_ID:
#        print("ERREUR CRITIQUE AU DÉMARRAGE: BOT_USER_ID non initialisé. Vérifiez SLACK_BOT_TOKEN.")
#        # exit(1) # Ou une autre gestion d'erreur si vous préférez
#    else:
#        print(f"Démarrage du serveur Flask local sur le port {os.environ.get('PORT', 8080)}")
#        app.run(debug=True, port=int(os.environ.get("PORT", 8080)), host="0.0.0.0")
