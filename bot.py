import os
import re
import json
import asyncio
import logging
import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
log = logging.getLogger("corpo-bot")

# ================= CONFIGURATION =================
TOKEN = os.getenv("DISCORD_TOKEN")
CODE_SECRET = os.getenv("CODE_SECRET", "TEST1234")

NOM_ROLE_NON_VERIFIE = os.getenv("NOM_ROLE_NON_VERIFIE", "Non-vérifié")
NOM_ROLE_CANDIDAT = os.getenv("NOM_ROLE_CANDIDAT", "candidat")

ROLES_VA = [
    r.strip() for r in os.getenv("ROLES_VA", "candidat,va traffic,va trial,va elite").split(",") if r.strip()
]

ROLES_STAFF = [
    r.strip() for r in os.getenv("ROLES_STAFF", "TEAM LEADER,manager va,CEO").split(",") if r.strip()
]

NOM_CATEGORIE_VA = os.getenv("NOM_CATEGORIE_VA", "——🟡——")
FORMAT_SALON_VA = os.getenv("FORMAT_SALON_VA", "╰🟡・{pseudo}")

NOM_SALON_ACCUEIL = os.getenv("NOM_SALON_ACCUEIL", "accueil-verification")
NOM_SALON_VOC_FORMATION = os.getenv("NOM_SALON_VOC_FORMATION", "formations")

HEURES_POST_RAW = os.getenv("HEURES_POST", "00:00,08:00,14:00,20:00")
HEURES_POST = []
for _h in HEURES_POST_RAW.split(","):
    _h = _h.strip()
    if ":" in _h:
        try:
            _hh, _mm = _h.split(":")
            HEURES_POST.append((int(_hh), int(_mm)))
        except ValueError:
            pass
if not HEURES_POST:
    HEURES_POST = [(0, 0), (8, 0), (14, 0), (20, 0)]

# Durées de suppression automatique (en secondes). 0 = désactivé.
DELAI_SUPPRESSION_POST = int(os.getenv("DELAI_SUPPRESSION_POST", "300"))   # 5 minutes par défaut
DELAI_SUPPRESSION_CALL = int(os.getenv("DELAI_SUPPRESSION_CALL", "600"))   # 10 minutes par défaut

TIMEZONE = ZoneInfo("Europe/Paris")
PLANIFIER_FILE = Path(__file__).parent / "calls_planifies.json"

CALLS_HEBDO_ENV = os.getenv("CALLS_HEBDO", "")

JOURS_FR = {
    "lundi": 0, "mardi": 1, "mercredi": 2, "jeudi": 3,
    "vendredi": 4, "samedi": 5, "dimanche": 6,
    "lun": 0, "mar": 1, "mer": 2, "jeu": 3, "ven": 4, "sam": 5, "dim": 6,
}
# =================================================

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN manquant dans les variables d'environnement.")

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)


# ---------- Persistance des calls planifiés ----------
def parser_calls_hebdo_env():
    resultat = []
    if not CALLS_HEBDO_ENV.strip():
        return resultat
    idx = 10000
    for bloc in CALLS_HEBDO_ENV.split("|"):
        bloc = bloc.strip()
        if not bloc:
            continue
        parts = bloc.split(maxsplit=2)
        if len(parts) < 3:
            continue
        jour_txt, heure_txt, message = parts[0].lower(), parts[1], parts[2]
        if jour_txt not in JOURS_FR:
            continue
        try:
            h, m = map(int, heure_txt.split(":"))
            datetime.time(h, m)
        except ValueError:
            continue
        resultat.append({
            "id": idx,
            "jour": JOURS_FR[jour_txt],
            "heure": f"{h:02d}:{m:02d}",
            "message": message,
            "vocal_id": None,
            "guild_id": 0,
            "source": "env"
        })
        idx += 1
    return resultat


def charger_planifications():
    data = {"next_id": 1, "prochains": [], "recurrents": []}
    if PLANIFIER_FILE.exists():
        try:
            with open(PLANIFIER_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            data.setdefault("next_id", 1)
            data.setdefault("prochains", [])
            data.setdefault("recurrents", [])
        except (json.JSONDecodeError, OSError):
            log.warning("Fichier calls_planifies.json illisible, réinitialisation.")

    env_calls = parser_calls_hebdo_env()
    existants = {(c.get("jour"), c.get("heure"), c.get("message")) for c in data["recurrents"]}
    for c in env_calls:
        cle = (c["jour"], c["heure"], c["message"])
        if cle not in existants:
            data["recurrents"].append(c)
    return data


def sauvegarder_planifications(data):
    try:
        with open(PLANIFIER_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError as e:
        log.warning(f"Impossible de sauvegarder les planifications : {e}")


# ---------- Fonctions utilitaires ----------
def get_roles_par_noms(guild: discord.Guild, noms):
    return [r for nom in noms if (r := discord.utils.get(guild.roles, name=nom))]


async def get_or_create_role(guild: discord.Guild, name: str):
    role = discord.utils.get(guild.roles, name=name)
    if not role:
        role = await guild.create_role(name=name, reason="Création automatique par le bot")
        log.info(f"Rôle créé : {name}")
    return role


async def set_perm_if_needed(channel, target, **perms):
    current = channel.overwrites_for(target)
    needs_update = False
    for perm, value in perms.items():
        if getattr(current, perm) != value:
            needs_update = True
            break
    if needs_update:
        try:
            await channel.set_permissions(target, **perms)
            await asyncio.sleep(0.6)
        except discord.Forbidden:
            log.warning(f"❌ Permission refusée sur {channel.name} pour {target}")


async def supprimer_message_apres(message: discord.Message, delai: int):
    if delai <= 0 or message is None:
        return
    await asyncio.sleep(delai)
    try:
        await message.delete()
    except (discord.NotFound, discord.Forbidden):
        pass


async def get_or_create_category(guild: discord.Guild, name: str):
    cat = discord.utils.get(guild.categories, name=name)
    if not cat:
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, manage_channels=True,
                manage_permissions=True, read_message_history=True,
            ),
        }
        cat = await guild.create_category(
            name=name, overwrites=overwrites, reason="Création automatique par le bot"
        )
    return cat


async def get_or_create_accueil(guild: discord.Guild, role_non_verifie: discord.Role, roles_va, roles_staff):
    salon = discord.utils.get(guild.text_channels, name=NOM_SALON_ACCUEIL)
    if not salon:
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            role_non_verifie: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True,
            ),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, manage_channels=True,
                manage_permissions=True, read_message_history=True,
            ),
        }
        for r in roles_va:
            overwrites[r] = discord.PermissionOverwrite(view_channel=False)
        for r in roles_staff:
            overwrites[r] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True
            )
        salon = await guild.create_text_channel(
            name=NOM_SALON_ACCUEIL, overwrites=overwrites,
            topic="Bienvenue ! Regardez la vidéo explicative puis entrez le code secret.",
            reason="Création automatique par le bot",
        )
    return salon


def get_salons_va(guild: discord.Guild):
    categorie = discord.utils.get(guild.categories, name=NOM_CATEGORIE_VA)
    return categorie.text_channels if categorie else []


def nettoyer_texte(texte: str) -> str:
    texte = texte.strip()
    if len(texte) >= 2 and texte[0] == texte[-1] and texte[0] in ('"', "'"):
        texte = texte[1:-1].strip()
    return texte


def resoudre_vocal(guild: discord.Guild, contenu: str):
    reste = contenu
    for cid in re.findall(r"<#(\d+)>", contenu):
        ch = guild.get_channel(int(cid))
        if isinstance(ch, discord.VoiceChannel):
            return ch, nettoyer_texte(contenu.replace(f"<#{cid}>", "").strip())
    vocal = discord.utils.get(guild.voice_channels, name=NOM_SALON_VOC_FORMATION)
    return vocal, nettoyer_texte(reste)


# ---------- Messages ----------
async def envoyer_bienvenue_accueil(salon: discord.TextChannel, member: discord.Member):
    embed = discord.Embed(
        description=(
            f"# ✨ **BIENVENUE DANS LA COMMUNAUTÉ !**\n\n"
            f"**Bonjour {member.mention} et ravi de t'accueillir parmi nous !** 🌟\n\n"
            "**Pour accéder à l'ensemble du serveur et à ton espace personnel :**\n"
            "**1️⃣ Regarde la vidéo explicative ci-dessus.**\n"
            "**2️⃣ Saisis le code secret dans ce salon.**\n\n"
            "**Dès que le code sera validé, ton aventure commencera officiellement !**"
        ),
        color=discord.Color.from_rgb(255, 200, 60),
    )
    embed.set_footer(text="L'équipe Corpo • À très vite !")
    await salon.send(embed=embed)


async def envoyer_rappel_poste(guild: discord.Guild, manuel: bool = False):
    embed = discord.Embed(
        description=(
            "# 🏆 **CHAMPION C'EST L'HEURE DE POSTER !**\n\n"
            "**Salut Champion !** ☀️\n\n"
            "**C'est le moment idéal pour partager ton contenu du jour dans ton salon privé.** "
            "**La régularité est la clé de la réussite, et chaque publication compte.**\n\n"
            "**💛 Merci pour ton sérieux et ton implication au quotidien. Lâche rien !**"
        ),
        color=discord.Color.from_rgb(255, 170, 0),
    )
    embed.set_footer(text="L'équipe Corpo • Bonne journée de travail, Champion !")

    salons = get_salons_va(guild)
    for salon in salons:
        try:
            msg = await salon.send(embed=embed)
            if DELAI_SUPPRESSION_POST > 0:
                bot.loop.create_task(supprimer_message_apres(msg, DELAI_SUPPRESSION_POST))
            await asyncio.sleep(0.4)
        except discord.Forbidden:
            pass
    return len(salons)


async def envoyer_call_formation(guild: discord.Guild, vocal_id, message_formation: str):
    vocal = guild.get_channel(vocal_id) if vocal_id else None
    if not isinstance(vocal, discord.VoiceChannel):
        vocal = discord.utils.get(guild.voice_channels, name=NOM_SALON_VOC_FORMATION)
    if vocal is None:
        return False

    lien = vocal.mention
    try:
        invite = await vocal.create_invite(max_age=3600, max_uses=0, reason="Session de formation")
        lien = invite.url
    except (discord.Forbidden, discord.HTTPException):
        pass

    embed = discord.Embed(
        description=(
            "# 🎓 **SESSION DE FORMATION EN DIRECT !**\n\n"
            "**Bonjour à toutes et à tous !**\n\n"
            "**Une session de formation encadrée commence dès maintenant.**\n\n"
            f"**📌 Au programme :** **{message_formation}**\n\n"
            f"**👉 Rejoignez l'appel vocal :** **{lien}**\n\n"
            "**Votre présence et votre participation font toute la différence. À tout de suite en vocal !**"
        ),
        color=discord.Color.from_rgb(220, 60, 60),
    )
    embed.set_footer(text="Équipe Formation • Corpo")

    for salon in get_salons_va(guild):
        try:
            msg = await salon.send(content="@here", embed=embed)
            if DELAI_SUPPRESSION_CALL > 0:
                bot.loop.create_task(supprimer_message_apres(msg, DELAI_SUPPRESSION_CALL))
            await asyncio.sleep(0.4)
        except discord.Forbidden:
            pass
    return True


# ---------- Réparation des permissions ----------
async def reparer_permissions(guild: discord.Guild):
    role_non_verifie = await get_or_create_role(guild, NOM_ROLE_NON_VERIFIE)
    await get_or_create_role(guild, NOM_ROLE_CANDIDAT)

    roles_va = get_roles_par_noms(guild, ROLES_VA)
    roles_staff = get_roles_par_noms(guild, ROLES_STAFF)

    ancienne_cat = discord.utils.get(guild.categories, name="Salons Privés VA")
    if ancienne_cat and ancienne_cat.name != NOM_CATEGORIE_VA:
        try:
            await ancienne_cat.edit(name=NOM_CATEGORIE_VA)
        except discord.Forbidden:
            pass

    cat_va = await get_or_create_category(guild, NOM_CATEGORIE_VA)

    # 1) Catégorie VA : cachée pour tous sauf staff + bot
    await set_perm_if_needed(cat_va, guild.default_role, view_channel=False)
    await set_perm_if_needed(cat_va, role_non_verifie, view_channel=False)
    for r in roles_va:
        await set_perm_if_needed(cat_va, r, view_channel=False)
    for r in roles_staff:
        await set_perm_if_needed(cat_va, r, view_channel=True)
    await set_perm_if_needed(cat_va, guild.me, view_channel=True, manage_channels=True, manage_permissions=True)

    # 2) Salon d'accueil : seul Non-vérifié + staff + bot le voit
    salon_accueil = await get_or_create_accueil(guild, role_non_verifie, roles_va, roles_staff)
    await set_perm_if_needed(salon_accueil, guild.default_role, view_channel=False)
    await set_perm_if_needed(salon_accueil, role_non_verifie, view_channel=True, send_messages=True, read_message_history=True)
    for r in roles_va:
        await set_perm_if_needed(salon_accueil, r, view_channel=False)
    for r in roles_staff:
        await set_perm_if_needed(salon_accueil, r, view_channel=True)
    await set_perm_if_needed(salon_accueil, guild.me, view_channel=True, send_messages=True, manage_channels=True, manage_permissions=True)

    # 3) Tous les autres salons hors catégorie VA
    for channel in guild.channels:
        if channel.id == salon_accueil.id:
            continue
        if isinstance(channel, discord.CategoryChannel) and channel.id == cat_va.id:
            continue
        if not isinstance(channel, discord.CategoryChannel) and getattr(channel, "category_id", None) == cat_va.id:
            continue

        await set_perm_if_needed(channel, guild.default_role, view_channel=False)
        await set_perm_if_needed(channel, role_non_verifie, view_channel=False)
        for r in roles_va:
            await set_perm_if_needed(channel, r, view_channel=True)
        for r in roles_staff:
            await set_perm_if_needed(channel, r, view_channel=True)

    # 4) Chaque salon VA : seul son membre + staff + bot le voit
    for salon in cat_va.text_channels:
        await set_perm_if_needed(salon, guild.default_role, view_channel=False)
        await set_perm_if_needed(salon, role_non_verifie, view_channel=False)
        for r in roles_va:
            await set_perm_if_needed(salon, r, view_channel=False)
        for r in roles_staff:
            await set_perm_if_needed(salon, r, view_channel=True, send_messages=True, read_message_history=True)
        await set_perm_if_needed(salon, guild.me, view_channel=True, send_messages=True, manage_channels=True, manage_permissions=True)

        for target, overwrite in list(salon.overwrites.items()):
            if isinstance(target, discord.Role):
                if target in roles_staff or target == guild.me.top_role:
                    continue
                if overwrite.view_channel is True:
                    try:
                        await salon.set_permissions(target, view_channel=False)
                        await asyncio.sleep(0.4)
                    except discord.Forbidden:
                        pass

    return salon_accueil, cat_va, roles_va, roles_staff


# ---------- Événements ----------
@bot.event
async def on_ready():
    log.info(f"✅ Bot connecté en tant que {bot.user} (ID: {bot.user.id})")
    log.info(f"⏰ Heures de poste : {', '.join(f'{h:02d}:{m:02d}' for h, m in HEURES_POST)}")
    log.info(f"🧹 Suppression auto : post={DELAI_SUPPRESSION_POST}s, call={DELAI_SUPPRESSION_CALL}s")
    if not rappel_quotidien.is_running():
        rappel_quotidien.start()
    if not verifier_calls_planifies.is_running():
        verifier_calls_planifies.start()


@bot.event
async def on_member_join(member: discord.Member):
    guild = member.guild
    role_non_verifie = await get_or_create_role(guild, NOM_ROLE_NON_VERIFIE)

    roles_va_objets = get_roles_par_noms(guild, ROLES_VA)
    a_retirer = [r for r in roles_va_objets if r in member.roles]
    if a_retirer:
        try:
            await member.remove_roles(*a_retirer, reason="Retrait des rôles VA avant vérification")
        except discord.Forbidden:
            pass

    if role_non_verifie and role_non_verifie not in member.roles:
        try:
            await member.add_roles(role_non_verifie)
        except discord.Forbidden:
            pass

    salon_accueil = discord.utils.get(guild.text_channels, name=NOM_SALON_ACCUEIL)
    if salon_accueil:
        try:
            await envoyer_bienvenue_accueil(salon_accueil, member)
        except discord.Forbidden:
            pass


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return

    if message.channel.name.lower() == NOM_SALON_ACCUEIL.lower():
        if message.content.strip() == CODE_SECRET:
            guild = message.guild
            member = message.author

            role_non_verifie = await get_or_create_role(guild, NOM_ROLE_NON_VERIFIE)
            role_candidat = await get_or_create_role(guild, NOM_ROLE_CANDIDAT)

            if role_non_verifie in member.roles:
                await member.remove_roles(role_non_verifie)
            if role_candidat not in member.roles:
                await member.add_roles(role_candidat)

            try:
                await message.delete()
            except discord.Forbidden:
                pass

            categorie = await get_or_create_category(guild, NOM_CATEGORIE_VA)
            nom_salon = FORMAT_SALON_VA.format(pseudo=member.name.lower())
            salon_existant = discord.utils.get(categorie.text_channels, name=nom_salon)

            roles_staff = get_roles_par_noms(guild, ROLES_STAFF)
            roles_va = get_roles_par_noms(guild, ROLES_VA)

            if not salon_existant:
                overwrites = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    member: discord.PermissionOverwrite(
                        view_channel=True, send_messages=True,
                        attach_files=True, read_message_history=True,
                    ),
                    guild.me: discord.PermissionOverwrite(
                        view_channel=True, send_messages=True, manage_channels=True,
                        manage_permissions=True, read_message_history=True,
                    ),
                }
                for r in roles_va:
                    overwrites[r] = discord.PermissionOverwrite(view_channel=False)
                for r in roles_staff:
                    overwrites[r] = discord.PermissionOverwrite(
                        view_channel=True, send_messages=True, read_message_history=True
                    )

                salon_existant = await guild.create_text_channel(
                    name=nom_salon, category=categorie, overwrites=overwrites
                )
                embed_salon = discord.Embed(
                    description=(
                        f"# 🌟 **TON ESPACE PRIVÉ EST PRÊT !**\n\n"
                        f"**Bienvenue {member.mention} dans ton salon personnel !**\n\n"
                        "**C'est ici que tu pourras travailler sereinement, partager tes contenus "
                        "et suivre ta progression au quotidien.**"
                    ),
                    color=discord.Color.from_rgb(255, 200, 60),
                )
                await salon_existant.send(embed=embed_salon)
            else:
                await salon_existant.set_permissions(
                    member, view_channel=True, send_messages=True,
                    attach_files=True, read_message_history=True,
                )
                for r in roles_va:
                    await set_perm_if_needed(salon_existant, r, view_channel=False)
                for r in roles_staff:
                    await set_perm_if_needed(salon_existant, r, view_channel=True, send_messages=True, read_message_history=True)

            confirmation = await message.channel.send(
                f"# ✅ **CODE VALIDÉ !**\n\n**Bravo {member.mention} !** 🎉\n"
                "**Tu rejoins officiellement le statut de candidat. "
                "Ton salon privé vient d'être débloqué.**"
            )
            bot.loop.create_task(supprimer_message_apres(confirmation, 8))

    await bot.process_commands(message)


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("# ❌ **PERMISSION REFUSÉE**\n\n**Tu n'as pas les permissions nécessaires.**")
    elif isinstance(error, commands.MemberNotFound):
        await ctx.send("# ❌ **MEMBRE INTROUVABLE**\n\n**Vérifie la mention.**")
    elif isinstance(error, commands.UnexpectedQuoteError):
        await ctx.send("# ❌ **GUILLEMETS INTERDITS**\n\n**N'utilise pas de guillemets.**")
    elif isinstance(error, commands.CommandInvokeError):
        log.exception("Erreur dans une commande", exc_info=error.original)
        await ctx.send(f"# ⚠️ **ERREUR**\n\n**`{error.original}`**")
    elif isinstance(error, commands.CommandNotFound):
        return


# ---------- Commandes ----------
@bot.command(name="setup")
@bot.command(name="reparer-perms")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setup(ctx):
    await ctx.send("# ⏳ **RÉPARATION DES PERMISSIONS...**\n\n**Merci de patienter.**")
    salon_accueil, cat_va, roles_va, roles_staff = await reparer_permissions(ctx.guild)
    await ctx.send(
        f"# ✅ **PERMISSIONS RÉPARÉES !**\n\n"
        f"**- Les VA ne voient que leur propre salon.**\n"
        f"**- Le staff (`TEAM LEADER`, `manager va`, `CEO`) voit tous les salons VA.**\n"
        f"**- Les non-vérifiés ne voient que {salon_accueil.mention}.**\n\n"
        f"**💡 Vérifie aussi qu'aucun rôle VA n'est donné par défaut à l'arrivée.**"
    )


@bot.command(name="lien-accueil")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def lien_accueil(ctx):
    salon = discord.utils.get(ctx.guild.text_channels, name=NOM_SALON_ACCUEIL)
    if not salon:
        await ctx.send("# ❌ **SALON INTROUVABLE**\n\n**Lance `!reparer-perms`.**")
        return
    try:
        invite = await salon.create_invite(max_age=0, max_uses=0, unique=True, reason="Lien d'accueil")
        await ctx.send(f"# 🔗 **LIEN D'ACCUEIL**\n\n**{invite.url}**")
    except discord.Forbidden:
        await ctx.send("# ❌ **Le bot n'a pas la permission Créer une invitation.**")


@bot.command(name="promouvoir")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def promouvoir(ctx, membre: discord.Member, *, nouveau_role: str):
    role_cible = discord.utils.get(ctx.guild.roles, name=nouveau_role.strip())
    if not role_cible:
        await ctx.send(f"# ❌ **RÔLE INTROUVABLE**\n\n**{', '.join(ROLES_VA)}**")
        return

    roles_va_objets = get_roles_par_noms(ctx.guild, ROLES_VA)
    a_retirer = [r for r in roles_va_objets if r in membre.roles and r.id != role_cible.id]
    if a_retirer:
        await membre.remove_roles(*a_retirer, reason="Promotion VA")
    if role_cible not in membre.roles:
        await membre.add_roles(role_cible, reason="Promotion VA")

    await ctx.send(f"# 🎉 **PROMOTION VALIDÉE !**\n\n**{membre.mention} passe au grade `{role_cible.name}`.**")


@bot.command(name="rappel-post")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def rappel_post(ctx):
    nb = await envoyer_rappel_poste(ctx.guild, manuel=True)
    await ctx.send(f"# ✅ **RAPPEL ENVOYÉ**\n\n**Dans `{nb}` salon(s) VA.**\n*(Suppression auto dans {DELAI_SUPPRESSION_POST}s)*")


@bot.command(name="heures-post")
async def heures_post(ctx):
    heures = ", ".join(f"`{h:02d}:{m:02d}`" for h, m in HEURES_POST)
    await ctx.send(f"# ⏰ **HEURES DE PUBLICATION**\n\n{heures}\n*(Suppression auto dans {DELAI_SUPPRESSION_POST}s)*")


@bot.command(name="call-formation")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def call_formation(ctx, *, contenu: str = ""):
    vocal, message = resoudre_vocal(ctx.guild, contenu)
    if vocal is None:
        await ctx.send(f"# ❌ **VOCAL INTROUVABLE**\n\n**`{NOM_SALON_VOC_FORMATION}`**")
        return
    message = message or "Session d'accompagnement et de suivi"
    await envoyer_call_formation(ctx.guild, vocal.id, message)
    await ctx.send(f"# ✅ **CALL DE FORMATION ENVOYÉ**\n\n*(Suppression auto dans {DELAI_SUPPRESSION_CALL}s)*")


@bot.command(name="planifier-call")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def planifier_call(ctx, date: str, heure: str, *, contenu: str = ""):
    try:
        dt = datetime.datetime.strptime(f"{date} {heure}", "%d/%m/%Y %H:%M").replace(tzinfo=TIMEZONE)
    except ValueError:
        await ctx.send("# ❌ **FORMAT INVALIDE**\n\n**`!planifier-call JJ/MM/AAAA HH:MM message`**")
        return
    if dt <= datetime.datetime.now(TIMEZONE):
        await ctx.send("# ❌ **DATE DÉPASSÉE**")
        return
    vocal, message = resoudre_vocal(ctx.guild, contenu)
    if vocal is None:
        await ctx.send("# ❌ **VOCAL INTROUVABLE**")
        return
    message = message or "Session d'accompagnement et de suivi"
    data = charger_planifications()
    cid = data["next_id"]
    data["next_id"] += 1
    data["prochains"].append({
        "id": cid, "date": dt.strftime("%Y-%m-%d %H:%M"),
        "message": message, "vocal_id": vocal.id, "guild_id": ctx.guild.id,
    })
    sauvegarder_planifications(data)
    await ctx.send(f"# 📅 **SESSION PLANIFIÉE**\n\n**`#{cid}` pour le `{dt.strftime('%d/%m/%Y à %H:%M')}`**")


@bot.command(name="planifier-call-hebdo")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def planifier_call_hebdo(ctx, jour: str, heure: str, *, contenu: str = ""):
    jour_key = jour.lower().strip()
    if jour_key not in JOURS_FR:
        await ctx.send("# ❌ **JOUR INVALIDE**")
        return
    try:
        h, m = map(int, heure.split(":"))
        datetime.time(h, m)
    except ValueError:
        await ctx.send("# ❌ **HEURE INVALIDE**")
        return
    vocal, message = resoudre_vocal(ctx.guild, contenu)
    if vocal is None:
        await ctx.send("# ❌ **VOCAL INTROUVABLE**")
        return
    message = message or "Session d'accompagnement et de suivi"
    data = charger_planifications()
    cid = data["next_id"]
    data["next_id"] += 1
    data["recurrents"].append({
        "id": cid, "jour": JOURS_FR[jour_key], "heure": f"{h:02d}:{m:02d}",
        "message": message, "vocal_id": vocal.id, "guild_id": ctx.guild.id,
    })
    sauvegarder_planifications(data)
    await ctx.send(f"# 🔁 **SESSION HEBDOMADAIRE PLANIFIÉE**\n\n**`#{cid}` chaque `{jour_key}` à `{h:02d}:{m:02d}`**")


@bot.command(name="liste-calls")
async def liste_calls(ctx):
    data = charger_planifications()
    embeds = []
    if data["prochains"]:
        desc = [f"**`#{c['id']}` — {c['date']} — {c['message']}**" for c in sorted(data["prochains"], key=lambda x: x["date"])]
        embeds.append(discord.Embed(title="📅 **SESSIONS PONCTUELLES**", description="\n".join(desc), color=discord.Color.blue()))
    if data["recurrents"]:
        jours_inv = {v: k for k, v in JOURS_FR.items() if len(k) > 3}
        desc = [f"**`#{c['id']}` — chaque {jours_inv.get(c['jour'])} à {c['heure']} — {c['message']}**" for c in data["recurrents"]]
        embeds.append(discord.Embed(title="🔁 **SESSIONS HEBDOMADAIRES**", description="\n".join(desc), color=discord.Color.purple()))
    if not embeds:
        await ctx.send("# ℹ️ **AUCUNE SESSION PLANIFIÉE**")
        return
    for e in embeds:
        await ctx.send(embed=e)


@bot.command(name="annuler-call")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def annuler_call(ctx, call_id: int):
    data = charger_planifications()
    for section in ("prochains", "recurrents"):
        for c in list(data[section]):
            if c["id"] == call_id:
                data[section].remove(c)
                sauvegarder_planifications(data)
                await ctx.send(f"# ✅ **SESSION `#{call_id}` ANNULÉE**")
                return
    await ctx.send(f"# ❌ **SESSION `#{call_id}` INTROUVABLE**")


@bot.command(name="aide")
async def aide(ctx):
    embed = discord.Embed(
        description=(
            "# 📖 **GUIDE DES COMMANDES**\n\n"
            "**`!setup` / `!reparer-perms` — Configure et verrouille tous les salons (admin)**\n"
            "**`!lien-accueil` — Lien vers `#accueil-verification` (admin)**\n"
            "**`!rappel-post` — Rappel immédiat (admin)**\n"
            "**`!call-formation message` — Call immédiat (admin)**\n"
            "**`!planifier-call JJ/MM/AAAA HH:MM message` — Call ponctuel (admin)**\n"
            "**`!planifier-call-hebdo lundi HH:MM message` — Call hebdo (admin)**\n"
            "**`!liste-calls` — Liste des calls**\n"
            "**`!annuler-call ID` — Annuler un call (admin)**\n"
            "**`!promouvoir @membre rôle` — Promouvoir un VA (admin)**\n"
            "**`!heures-post` — Heures de publication**"
        ),
        color=discord.Color.from_rgb(255, 200, 60)
    )
    await ctx.send(embed=embed)


# ---------- Tâches automatiques ----------
@tasks.loop(minutes=1)
async def rappel_quotidien():
    now = datetime.datetime.now(TIMEZONE)
    if (now.hour, now.minute) in HEURES_POST:
        for guild in bot.guilds:
            await envoyer_rappel_poste(guild)


@tasks.loop(minutes=1)
async def verifier_calls_planifies():
    now = datetime.datetime.now(TIMEZONE)
    data = charger_planifications()
    modifie = False

    for call in list(data["prochains"]):
        try:
            dt = datetime.datetime.strptime(call["date"], "%Y-%m-%d %H:%M").replace(tzinfo=TIMEZONE)
        except (ValueError, KeyError):
            data["prochains"].remove(call)
            modifie = True
            continue
        if now >= dt:
            guilds = [bot.get_guild(call["guild_id"])] if call.get("guild_id") else bot.guilds
            for guild in guilds:
                if guild:
                    await envoyer_call_formation(guild, call.get("vocal_id"), call["message"])
            data["prochains"].remove(call)
            modifie = True

    for call in data["recurrents"]:
        if now.weekday() == call.get("jour"):
            try:
                h, m = map(int, call["heure"].split(":"))
            except (ValueError, KeyError):
                continue
            if now.hour == h and now.minute == m:
                guilds = [bot.get_guild(call["guild_id"])] if call.get("guild_id") else bot.guilds
                for guild in guilds:
                    if guild:
                        await envoyer_call_formation(guild, call.get("vocal_id"), call["message"])

    if modifie:
        sauvegarder_planifications(data)


if __name__ == "__main__":
    bot.run(TOKEN)