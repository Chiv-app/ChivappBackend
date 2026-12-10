import logging
from datetime import datetime
from typing import List
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session, joinedload

from app.api import deps
from app.api.profile_helpers import (
    auto_verify_contractor_profile_if_complete,
    auto_verify_musician_profile_if_complete,
    demote_published_profile_if_changed,
    get_or_create_contractor_profile,
    get_or_create_musician_profile,
)
from app.models.booking import Booking, BookingReview, BookingStatus
from app.models.contractor_recommendation import ContractorRecommendation
from app.models.user import User, UserRole
from app.models.musician_profile import AvailabilityType, MusicianProfile
from app.models.musician_media import MusicianMedia, MediaType
from app.models.contractor_profile import ContractorProfile
from app.models.profile_status import ProfileStatus
from app.schemas.profiles import (
    MusicianProfileSummaryOut,
    MusicianProfileCreate,
    MusicianProfileUpdate,
    MusicianProfileOut,
    ContractorProfileCreate,
    ContractorProfileUpdate,
    ContractorProfileOut,
    ContractorProfilePublicOut,
    ContractorPublicRecommendationOut,
    MusicianProfileListOut,
    MusicianProfilePublicOut,
    MusicianPublicReviewOut,
    ProfileValidationOut,
    ValidationStepOut,
    MusicianContractGenerateOut,
    ContractorContractGenerateOut,
    PlatformStatsOut,
)
from app.services.contract_pdf import (
    DEFAULT_CONTRACT_TEMPLATE_TITLE,
    build_default_contract_template_body,
    contract_html_text_length,
    generate_musician_contract_pdf,
)
from app.services.booking_notifications import (
    notify_profile_needs_resubmit,
    notify_profile_submitted,
)
from app.services.profile_validation import (
    validate_contractor_profile,
    validate_musician_profile,
)
from app.services.profile_visibility import is_musician_listed_publicly
from app.services.musician_profiles import (
    MAX_PROFILES_PER_USER,
    PERSON_FIELDS,
    copy_person_data,
    count_user_profiles,
    list_user_profiles,
    profile_summary,
    public_team,
    sibling_profiles,
)
from app.services.profile_details import normalize_type_and_details
from app.services.repertoire import prepare_musician_updates, repertoire_from_profile
from app.services.public_cache import (
    get_or_set_json,
    invalidate_public_catalog_cache,
    make_cache_key,
)
from app.services.uniqueness import (
    assert_document_number_unique,
    assert_phone_unique,
    assert_stage_name_unique,
    assert_username_unique,
    next_available_handle,
    next_available_musician_slug,
    normalize_username,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/profiles", tags=["Profiles"])

@router.get("/check-username")
def check_username(
    username: str,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
):
    norm = normalize_username(username)
    if not norm:
        return {"available": False, "message": "Ingresa un nombre de usuario."}
    try:
        valid_norm = assert_username_unique(db, norm, exclude_user_id=current_user.id)
        return {
            "available": True,
            "message": "Nombre de usuario disponible.",
            "normalized": valid_norm,
        }
    except HTTPException as exc:
        return {"available": False, "message": str(exc.detail)}

@router.get("/reviews/latest", response_model=list[MusicianPublicReviewOut])
def get_latest_platform_reviews(
    db: Session = Depends(deps.get_db),
    limit: int = Query(default=6, ge=1, le=50),
):
    """Devuelve las reseñas más recientes de toda la plataforma."""
    rows = (
        db.query(BookingReview, Booking)
        .join(Booking, Booking.id == BookingReview.booking_id)
        .options(joinedload(BookingReview.author))
        .filter(
            BookingReview.is_final.is_(True),
            BookingReview.comment.isnot(None),
        )
        .order_by(BookingReview.created_at.desc())
        .limit(limit)
        .all()
    )
    reviews: list[MusicianPublicReviewOut] = []
    for review, booking in rows:
        author_label = "Anónimo"
        if review.guest_name:
            author_label = review.guest_name
        elif review.author and review.author.fullname:
            author_label = review.author.fullname.split(" ")[0]
        reviews.append(
            MusicianPublicReviewOut(
                id=review.id,
                rating=review.rating,
                comment=review.comment or "",
                author_label=author_label,
                event_type=booking.event_type,
                created_at=review.created_at,
            )
        )
    return reviews




def _published_musician_query(db: Session):
    return (
        db.query(MusicianProfile)
        .join(User)
        .options(joinedload(MusicianProfile.user))
        .filter(
            MusicianProfile.status == ProfileStatus.published,
            User.is_verified.is_(True),
            User.is_active.is_(True),
        )
        .order_by(MusicianProfile.created_at.desc(), MusicianProfile.id.asc())
    )


def _to_musician_list_out(
    db: Session,
    profile: MusicianProfile,
    *,
    preloaded_images: list[str] | None = None,
) -> MusicianProfileListOut:
    repertoire = repertoire_from_profile(profile)
    if preloaded_images is not None:
        gallery = list(preloaded_images) if preloaded_images else list(profile.gallery_images or [])
    else:
        gallery = _musician_gallery_images(db, profile)
    # Ensure profile photo is first in the carousel when present.
    if profile.profile_image_url and profile.profile_image_url not in gallery:
        gallery = [profile.profile_image_url, *gallery]
    elif profile.profile_image_url and gallery and gallery[0] != profile.profile_image_url:
        gallery = [profile.profile_image_url, *[u for u in gallery if u != profile.profile_image_url]]

    return MusicianProfileListOut(
        id=profile.id,
        stage_name=profile.stage_name,
        slug=profile.slug,
        profile_type=profile.profile_type or "solo",
        group_size=profile.group_size,
        bio=profile.bio,
        genres=profile.genres or [],
        instruments=profile.instruments or [],
        songs=[item["title"] for item in repertoire] or (profile.songs or []),
        repertoire=repertoire,
        price_per_hour=float(profile.price_per_hour) if profile.price_per_hour is not None else None,
        price_per_event=float(profile.price_per_event) if profile.price_per_event is not None else None,
        availability_type=profile.availability_type,
        location_city=profile.location_city,
        location_zone=profile.location_zone,
        rating_avg=float(profile.rating_avg) if profile.rating_avg is not None else None,
        rating_count=profile.rating_count,
        profile_image_url=profile.profile_image_url,
        gallery_images=gallery,
        videos=profile.videos or [],
        showreel_video_url=getattr(profile, "showreel_video_url", None),
        is_verified=profile.user.is_verified,
    )


def _musician_public_reviews(
    db: Session, musician_id, *, limit: int = 20
) -> list[MusicianPublicReviewOut]:
    rows = (
        db.query(BookingReview, Booking)
        .join(Booking, Booking.id == BookingReview.booking_id)
        .options(joinedload(BookingReview.author))
        .filter(
            Booking.musician_id == musician_id,
            BookingReview.is_final.is_(True),
            BookingReview.comment.isnot(None),
        )
        .order_by(BookingReview.created_at.desc())
        .limit(limit)
        .all()
    )
    reviews: list[MusicianPublicReviewOut] = []
    for review, booking in rows:
        author_label = "Cliente verificado"
        if review.author and review.author.fullname:
            author_label = review.author.fullname.split(" ")[0]
        elif getattr(review, "guest_name", None):
            author_label = str(review.guest_name).strip().split(" ")[0] or "Cliente"
        reviews.append(
            MusicianPublicReviewOut(
                id=review.id,
                rating=review.rating,
                comment=review.comment or "",
                author_label=author_label,
                event_type=booking.event_type,
                created_at=review.created_at,
            )
        )
    return reviews


def _musician_gallery_images(db: Session, profile: MusicianProfile) -> list[str]:
    """Prefer uploaded media gallery; fall back to legacy profile.gallery_images."""
    media_urls = [
        row.url
        for row in (
            db.query(MusicianMedia)
            .filter(
                MusicianMedia.musician_id == profile.id,
                MusicianMedia.type == MediaType.image,
            )
            .order_by(MusicianMedia.order_index.asc(), MusicianMedia.created_at.asc())
            .all()
        )
        if row.url
    ]
    if media_urls:
        return media_urls
    return list(profile.gallery_images or [])


def _to_musician_public_out(
    db: Session, profile: MusicianProfile
) -> MusicianProfilePublicOut:
    repertoire = repertoire_from_profile(profile)
    team, plays_with = public_team(db, profile)
    return MusicianProfilePublicOut(
        members=team,
        plays_with=plays_with,
        id=profile.id,
        stage_name=profile.stage_name,
        slug=profile.slug,
        profile_type=profile.profile_type or "solo",
        group_size=profile.group_size,
        details=profile.details or {},
        bio=profile.bio,
        genres=profile.genres or [],
        instruments=profile.instruments or [],
        songs=[item["title"] for item in repertoire] or (profile.songs or []),
        repertoire=repertoire,
        price_per_hour=float(profile.price_per_hour) if profile.price_per_hour is not None else None,
        price_per_event=float(profile.price_per_event) if profile.price_per_event is not None else None,
        portfolio_description=profile.portfolio_description,
        location_city=profile.location_city,
        location_zone=profile.location_zone,
        availability_type=profile.availability_type,
        rating_avg=float(profile.rating_avg) if profile.rating_avg is not None else None,
        rating_count=profile.rating_count,
        profile_image_url=profile.profile_image_url,
        gallery_images=_musician_gallery_images(db, profile),
        videos=profile.videos or [],
        showreel_video_url=getattr(profile, "showreel_video_url", None),
        instagram_url=profile.instagram_url,
        facebook_url=profile.facebook_url,
        tiktok_url=profile.tiktok_url,
        youtube_channel_url=profile.youtube_channel_url,
        spotify_url=profile.spotify_url,
        website_url=profile.website_url,
        is_verified=profile.user.is_verified,
        reviews=_musician_public_reviews(db, profile.id),
    )


def _validation_out(result) -> ProfileValidationOut:
    return ProfileValidationOut(
        status=result.status,
        current_step=result.current_step,
        steps=[
            ValidationStepOut(
                id=step.id,
                key=step.key,
                label=step.label,
                completed=step.completed,
                missing=step.missing,
                required=getattr(step, "required", True),
            )
            for step in result.steps
        ],
        can_submit=result.can_submit,
        is_public=result.is_public,
        is_ensemble_only=getattr(result, 'is_ensemble_only', False),
        is_listed=getattr(result, 'is_listed', result.is_public),
    )


def _with_public_team(db: Session, profile: MusicianProfile) -> MusicianProfile:
    members, plays_with = public_team(db, profile)
    profile.members = members  # type: ignore[attr-defined]
    profile.plays_with = plays_with  # type: ignore[attr-defined]
    return profile


def _get_musician_profile_or_404(db: Session, current_user: User) -> MusicianProfile:
    profile = get_or_create_musician_profile(db, current_user)
    return _with_public_team(db, profile)


def _get_contractor_profile_or_404(db: Session, current_user: User) -> ContractorProfile:
    profile = get_or_create_contractor_profile(db, current_user)
    return profile


# =========================
#       PLATFORM STATS
# =========================

@router.get(
    "/stats",
    response_model=PlatformStatsOut,
    status_code=status.HTTP_200_OK,
)
def get_platform_stats(response: Response, db: Session = Depends(deps.get_db)):
    """Cifras reales y públicas para la landing (sin datos inventados)."""
    response.headers["Cache-Control"] = "public, max-age=60"

    def _compute() -> dict:
        candidates = _published_musician_query(db).all()
        listed = [p for p in candidates if is_musician_listed_publicly(db, p)]

        ratings = [float(p.rating_avg) for p in listed if p.rating_avg is not None]
        average_rating = round(sum(ratings) / len(ratings), 1) if ratings else None

        completed_bookings_count = (
            db.query(Booking).filter(Booking.status == BookingStatus.completed).count()
        )

        return PlatformStatsOut(
            musicians_count=len(listed),
            completed_bookings_count=completed_bookings_count,
            average_rating=average_rating,
        ).model_dump(mode="json")

    return get_or_set_json("platform_stats", 60, _compute)


# =========================
#       MUSICIAN
# =========================

@router.get(
    "/musicians",
    response_model=List[MusicianProfileListOut],
    status_code=status.HTTP_200_OK,
)
def list_musician_profiles(
    response: Response,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=50),
    db: Session = Depends(deps.get_db),
):
    response.headers["Cache-Control"] = "public, max-age=30"

    def _compute() -> dict:
        base_query = (
            db.query(MusicianProfile)
            .join(User)
            .filter(
                MusicianProfile.status == ProfileStatus.published,
                MusicianProfile.is_ensemble_only.is_(False),
                User.is_verified.is_(True),
                User.is_active.is_(True),
            )
        )
        total = base_query.count()
        page = (
            base_query.options(joinedload(MusicianProfile.user))
            .order_by(MusicianProfile.created_at.desc(), MusicianProfile.id.asc())
            .offset(skip)
            .limit(limit)
            .all()
        )
        if not page:
            return {"total": total, "items": []}
        # Batch-load gallery images in a single query to avoid N+1 per musician.
        page_ids = [p.id for p in page]
        media_rows = (
            db.query(MusicianMedia.musician_id, MusicianMedia.url)
            .filter(
                MusicianMedia.musician_id.in_(page_ids),
                MusicianMedia.type == MediaType.image,
            )
            .order_by(
                MusicianMedia.musician_id.asc(),
                MusicianMedia.order_index.asc(),
                MusicianMedia.created_at.asc(),
            )
            .all()
        )
        images_by_musician: dict = {}
        for mid, url in media_rows:
            if url:
                images_by_musician.setdefault(mid, []).append(url)
        results = [
            _to_musician_list_out(
                db,
                profile,
                preloaded_images=images_by_musician.get(profile.id),
            ).model_dump(mode="json")
            for profile in page
        ]
        return {"total": total, "items": results}

    cached = get_or_set_json(
        make_cache_key("musicians_list", {"skip": skip, "limit": limit}),
        30,
        _compute,
    )
    response.headers["X-Total-Count"] = str(cached["total"])
    return cached["items"]


@router.get(
    "/musician/me",
    response_model=MusicianProfileOut,
    status_code=status.HTTP_200_OK,
)
def get_my_musician_profile(
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    if current_user.role != UserRole.musician:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo los músicos pueden acceder a su perfil de músico",
        )
    return _get_musician_profile_or_404(db, current_user)


@router.get(
    "/musician/me/status",
    response_model=ProfileValidationOut,
    status_code=status.HTTP_200_OK,
)
def get_my_musician_profile_status(
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    if current_user.role != UserRole.musician:
        raise HTTPException(status_code=403, detail="Solo los músicos pueden acceder")
    profile = _get_musician_profile_or_404(db, current_user)
    return _validation_out(validate_musician_profile(db, profile))


@router.post(
    "/musician/submit",
    response_model=MusicianProfileOut,
    status_code=status.HTTP_200_OK,
)
def submit_musician_profile(
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    if current_user.role != UserRole.musician:
        raise HTTPException(status_code=403, detail="Solo los músicos pueden enviar su perfil")

    profile = _get_musician_profile_or_404(db, current_user)
    # Quien no personalizó su contrato usa el contrato por defecto de Chivapp: no tiene que escribirlo.
    if contract_html_text_length(profile.contract_template_body) < 50:
        profile.contract_template_title = profile.contract_template_title or DEFAULT_CONTRACT_TEMPLATE_TITLE
        profile.contract_template_body = build_default_contract_template_body()
    validation = validate_musician_profile(db, profile)
    if not validation.can_submit:
        raise HTTPException(
            status_code=400,
            detail=f"Completa tu perfil antes de enviarlo. Faltan: {', '.join(validation.missing_fields)}",
        )

    now = datetime.utcnow()
    profile.status = ProfileStatus.pending_review
    profile.submitted_at = now
    profile.rejection_reason = None
    notify_profile_submitted(
        db,
        user=current_user,
        profile_role="musician",
        profile_id=str(profile.id),
        display_name=profile.stage_name or current_user.fullname or current_user.email,
    )
    db.commit()
    db.refresh(profile)
    invalidate_public_catalog_cache()
    return _with_public_team(db, profile)


@router.post(
    "/musician/activate-basic",
    response_model=MusicianProfileOut,
    status_code=status.HTTP_200_OK,
)
def activate_musician_basic_profile(
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Activación express (Perfil Básico): requiere solo nombre artístico, género, ciudad y tarifa.
    Autogenera usuario/slug y plantilla de contrato por defecto y deja el perfil operativo al instante
    (agenda, enlaces de pago y URL pública). Para aparecer en el catálogo público basta 1 foto.
    """
    from app.services.profile_visibility import musician_has_price

    if current_user.role != UserRole.musician:
        raise HTTPException(
            status_code=403,
            detail="Solo los músicos pueden activar su perfil",
        )

    profile = _get_musician_profile_or_404(db, current_user)

    missing: list[str] = []
    if not (profile.stage_name or "").strip():
        missing.append("nombre artístico")
    if not profile.genres:
        missing.append("género musical")
    if not (profile.location_city or "").strip():
        missing.append("ciudad")
    if not musician_has_price(profile):
        missing.append("tarifa")
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"Completa los datos básicos antes de activar tu perfil. Faltan: {', '.join(missing)}",
        )

    if contract_html_text_length(profile.contract_template_body) < 50:
        profile.contract_template_title = (
            profile.contract_template_title or DEFAULT_CONTRACT_TEMPLATE_TITLE
        )
        profile.contract_template_body = build_default_contract_template_body()

    if not (profile.slug or "").strip():
        profile.slug = next_available_musician_slug(
            db, profile.stage_name or current_user.fullname or "artista", exclude_profile_id=profile.id
        )
    if not (current_user.username or "").strip():
        current_user.username = profile.slug

    now = datetime.utcnow()
    profile.status = ProfileStatus.published
    profile.submitted_at = profile.submitted_at or now
    profile.published_at = profile.published_at or now
    profile.rejection_reason = None
    if current_user.is_active:
        current_user.is_verified = True

    db.commit()
    db.refresh(profile)
    invalidate_public_catalog_cache()
    return _with_public_team(db, profile)


@router.post(
    "/musician/contract/generate",
    response_model=MusicianContractGenerateOut,
    status_code=status.HTTP_200_OK,
)
def generate_my_musician_contract(
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    if current_user.role != UserRole.musician:
        raise HTTPException(status_code=403, detail="Solo los músicos pueden generar contratos")

    profile = _get_musician_profile_or_404(db, current_user)
    if contract_html_text_length(profile.contract_template_body) < 50:
        raise HTTPException(
            status_code=400,
            detail="Define la plantilla de contrato antes de generar el PDF",
        )

    pdf_url = generate_musician_contract_pdf(profile, current_user, db=db)
    profile.contract_pdf_url = pdf_url
    db.commit()
    return MusicianContractGenerateOut(contract_pdf_url=pdf_url)


@router.post(
    "/contractor/contract/generate",
    response_model=ContractorContractGenerateOut,
    status_code=status.HTTP_200_OK,
)
def generate_my_contractor_contract(
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    raise HTTPException(
        status_code=403,
        detail="Solo los músicos pueden diseñar plantillas PDF de contrato",
    )


@router.post(
    "/musician",
    response_model=MusicianProfileOut,
    status_code=status.HTTP_201_CREATED,
)
def create_musician_profile(
    payload: MusicianProfileCreate,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    if current_user.role != UserRole.musician:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo usuarios con rol 'musician' pueden crear este perfil",
        )

    if count_user_profiles(db, current_user) > 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El perfil de músico ya existe. Debes actualizarlo.",
        )

    from app.services.uploads import assert_private_upload_owned

    data = prepare_musician_updates(payload.model_dump())
    data = normalize_type_and_details(db, current_user, data)
    for priv_field, label in (("id_document_url", "documento de identidad"), ("signature_image_url", "firma")):
        val = data.get(priv_field)
        if val:
            assert_private_upload_owned(db, val, current_user.id, label)
    if data.get("availability_type") is None:
        data["availability_type"] = AvailabilityType.both

    if "stage_name" in data:
        stage_name = assert_stage_name_unique(db, data.get("stage_name"))
        if not stage_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El nombre de artista es obligatorio",
            )
        data["stage_name"] = stage_name
        data["slug"] = next_available_musician_slug(db, stage_name)

    profile = MusicianProfile(
        user_id=current_user.id,
        is_primary=True,
        status=ProfileStatus.draft,
        **data,
    )

    db.add(profile)
    db.flush()
    auto_verify_musician_profile_if_complete(db, profile)
    db.commit()
    db.refresh(profile)

    return _with_public_team(db, profile)


@router.get("/musician/mine", response_model=list[MusicianProfileSummaryOut])
def list_my_musician_profiles(
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Los perfiles artísticos de la persona, el principal primero (alimenta el selector de perfil)."""
    if current_user.role != UserRole.musician:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo usuarios con rol 'musician' tienen perfiles de músico",
        )
    return [profile_summary(p) for p in list_user_profiles(db, current_user)]


@router.post(
    "/musician/additional",
    response_model=MusicianProfileOut,
    status_code=status.HTTP_201_CREATED,
)
def create_additional_musician_profile(
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Crea un perfil artístico adicional en borrador. Reutiliza documento, firma y cobro de la persona."""
    if current_user.role != UserRole.musician:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo usuarios con rol 'musician' pueden crear perfiles",
        )
    profiles = list_user_profiles(db, current_user)
    if not profiles:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Primero crea tu perfil principal.",
        )
    if len(profiles) >= MAX_PROFILES_PER_USER:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Puedes tener hasta {MAX_PROFILES_PER_USER} perfiles.",
        )
    primary = profiles[0]
    if primary.status == ProfileStatus.draft:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Termina y envía tu primer perfil antes de agregar otro.",
        )
    # Un solo borrador adicional a la vez: evita acumular perfiles vacíos.
    for existing in profiles[1:]:
        if existing.status == ProfileStatus.draft and not (existing.stage_name or "").strip():
            return _with_public_team(db, existing)

    profile = MusicianProfile(
        user_id=current_user.id,
        is_primary=False,
        status=ProfileStatus.draft,
        availability_type=AvailabilityType.both,
    )
    copy_person_data(primary, profile)
    db.add(profile)
    db.commit()
    db.refresh(profile)
    return _with_public_team(db, profile)


def _delete_draft_additional_profile(
    db: Session,
    current_user: User,
    target_profile: MusicianProfile | None,
) -> Response:
    if current_user.role != UserRole.musician:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo usuarios con rol 'musician' pueden eliminar perfiles",
        )
    if not target_profile or target_profile.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Perfil no encontrado.",
        )
    if target_profile.is_primary:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No puedes eliminar tu perfil principal.",
        )
    if target_profile.status != ProfileStatus.draft:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Solo puedes cancelar un perfil adicional mientras esté en borrador.",
        )
    has_bookings = (
        db.query(Booking.id)
        .filter(Booking.musician_id == target_profile.id)
        .first()
        is not None
    )
    if has_bookings:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No puedes eliminar un perfil que ya tiene reservas registradas.",
        )

    from app.models.ensemble_member import EnsembleMember
    from app.models.musician_availability import MusicianAvailability

    db.query(MusicianAvailability).filter(
        MusicianAvailability.musician_id == target_profile.id
    ).delete(synchronize_session=False)
    db.query(MusicianMedia).filter(
        MusicianMedia.musician_id == target_profile.id
    ).delete(synchronize_session=False)
    db.query(EnsembleMember).filter(
        EnsembleMember.profile_id == target_profile.id
    ).delete(synchronize_session=False)
    db.delete(target_profile)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete(
    "/musician/additional",
    status_code=status.HTTP_204_NO_CONTENT,
)
def cancel_active_additional_musician_profile(
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Cancela y elimina el perfil adicional en borrador actualmente seleccionado."""
    profile = _get_musician_profile_or_404(db, current_user)
    return _delete_draft_additional_profile(db, current_user, profile)


@router.delete(
    "/musician/additional/{profile_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_additional_musician_profile_by_id(
    profile_id: UUID,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    """Cancela y elimina un perfil adicional en borrador por su ID."""
    target = (
        db.query(MusicianProfile)
        .filter(
            MusicianProfile.id == profile_id,
            MusicianProfile.user_id == current_user.id,
        )
        .first()
    )
    return _delete_draft_additional_profile(db, current_user, target)


@router.put(
    "/musician",
    response_model=MusicianProfileOut,
    status_code=status.HTTP_200_OK,
)
def update_musician_profile(
    payload: MusicianProfileUpdate,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    if current_user.role != UserRole.musician:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo usuarios con rol 'musician' pueden editar este perfil",
        )

    profile = _get_musician_profile_or_404(db, current_user)

    from app.services.uploads import assert_private_upload_owned

    updates = prepare_musician_updates(payload.model_dump(exclude_unset=True))
    updates = normalize_type_and_details(
        db,
        current_user,
        updates,
        current_type=profile.profile_type or "solo",
        current_group_size=profile.group_size,
        current_details=profile.details,
        profile=profile,
    )
    for priv_field, label in (("id_document_url", "documento de identidad"), ("signature_image_url", "firma")):
        val = updates.get(priv_field)
        if val:
            assert_private_upload_owned(db, val, current_user.id, label)

    new_username_val: str | None = None
    if "username" in updates:
        raw_username = updates.pop("username")
        # El usuario es de la cuenta y va de la mano del perfil principal: un perfil adicional no lo cambia.
        if not profile.is_primary:
            raw_username = None
        if raw_username is not None and raw_username.strip():
            new_username_val = assert_username_unique(
                db,
                raw_username,
                exclude_user_id=current_user.id,
            )
            current_user.username = new_username_val
            profile.slug = new_username_val

    fullname_changed = False
    if "fullname" in updates:
        raw_fullname = updates.pop("fullname")
        if raw_fullname is not None:
            clean_fullname = raw_fullname.strip()
            if len(clean_fullname) < 2:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="El nombre completo debe tener al menos 2 caracteres",
                )
            if (current_user.fullname or "").strip() != clean_fullname:
                fullname_changed = True
            current_user.fullname = clean_fullname

    if "phone" in updates:
        raw_phone = updates.pop("phone")
        if raw_phone is not None:
            clean_phone = str(raw_phone).strip()
            current_user.phone = (
                assert_phone_unique(db, clean_phone, exclude_user_id=current_user.id)
                if clean_phone
                else None
            )

    if "stage_name" in updates:
        raw_stage = updates.get("stage_name")
        if raw_stage and str(raw_stage).strip():
            stage_name = assert_stage_name_unique(
                db,
                raw_stage,
                exclude_profile_id=profile.id,
            )
            updates["stage_name"] = stage_name
            # Keep profile slug aligned with username if defined; otherwise fallback to stage_name slug
            if not profile.is_primary:
                # Un perfil adicional tiene su propio enlace, derivado de su nombre artístico.
                updates["slug"] = next_available_musician_slug(db, stage_name, exclude_profile_id=profile.id)
            elif new_username_val:
                updates["slug"] = new_username_val
            elif current_user.username:
                updates["slug"] = current_user.username
            else:
                # Alta guiada: la persona no elige un usuario; se genera uno libre a partir de su
                # nombre artístico y el perfil usa el mismo identificador como slug.
                handle = next_available_handle(
                    db,
                    stage_name,
                    exclude_user_id=current_user.id,
                    exclude_profile_id=profile.id,
                )
                current_user.username = handle
                updates["slug"] = handle
        else:
            if profile.status == ProfileStatus.draft:
                updates["stage_name"] = None
                if not new_username_val and not current_user.username:
                    updates["slug"] = None
            else:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="El nombre de artista es obligatorio",
                )

    from app.api.profile_helpers import NON_DEMOTING_FIELDS, _profile_values_equal
    from app.services.booking_notifications import notify_user

    changed_payout_fields = [
        f
        for f in NON_DEMOTING_FIELDS
        if f in updates and not _profile_values_equal(getattr(profile, f, None), updates[f])
    ]

    demoted = demote_published_profile_if_changed(
        profile,
        updates,
        fullname_changed=fullname_changed,
    )
    if demoted:
        notify_profile_needs_resubmit(
            db,
            user=current_user,
            profile_role="musician",
            profile_id=str(profile.id),
            reason="Actualizaste tu documento de identidad o nombre legal. Nuestro equipo revisará nuevamente tus datos.",
        )
        notify_profile_submitted(
            db,
            user=current_user,
            profile_role="musician",
            profile_id=str(profile.id),
            display_name=profile.stage_name or current_user.fullname or current_user.email,
        )
    if changed_payout_fields:
        notify_user(
            db,
            user=current_user,
            type="payout_info_updated",
            title="Datos de cobro actualizados",
            message=(
                "Se actualizaron tus datos de cobro y cuenta de pago. "
                "Si no realizaste este cambio, cambia tu contraseña de inmediato y contacta a soporte."
            ),
            meta={"changed_fields": sorted(changed_payout_fields)},
        )
        # S-07: aviso también por correo (nunca incluye números de cuenta); si el cambio no lo hizo
        # el dueño, es la señal para frenar un pago antes de que salga.
        try:
            from app.services.email.auth_emails import send_payout_data_changed_email

            send_payout_data_changed_email(db, current_user, changed_payout_fields)
        except Exception as exc:  # el aviso nunca debe impedir guardar el perfil
            logger.warning("No se pudo enviar el aviso de cambio de datos de cobro: %s", exc)

    # Documento, firma y cobro son de la persona: se copian a sus otros perfiles.
    person_updates = {k: v for k, v in updates.items() if k in PERSON_FIELDS}
    if person_updates or fullname_changed:
        for sibling in sibling_profiles(db, profile):
            demote_published_profile_if_changed(
                sibling,
                person_updates,
                fullname_changed=fullname_changed,
            )

    videos = profile.videos or []
    showreel = getattr(profile, "showreel_video_url", None)
    if showreel and showreel not in videos:
        profile.showreel_video_url = None

    db.commit()
    db.refresh(profile)
    invalidate_public_catalog_cache()

    return _with_public_team(db, profile)


@router.post(
    "/musician/onboard",
    response_model=MusicianProfileOut,
    status_code=status.HTTP_200_OK,
)
def onboard_musician_profile(
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    if current_user.role != UserRole.musician:
        raise HTTPException(status_code=403, detail="Solo los músicos pueden realizar el onboarding")

    profile = _get_musician_profile_or_404(db, current_user)
    
    if profile.status in (ProfileStatus.published, ProfileStatus.pending_review):
        return profile

    missing_onboard: list[str] = []
    if not (profile.stage_name and profile.stage_name.strip()):
        missing_onboard.append("stage_name")
    if not profile.genres or len(profile.genres) == 0:
        missing_onboard.append("genres")
    if not (profile.location_city and profile.location_city.strip()):
        missing_onboard.append("location_city")
    has_photo = bool(profile.profile_image_url and profile.profile_image_url.strip()) or (
        db.query(MusicianMedia)
        .filter(
            MusicianMedia.musician_id == profile.id,
            MusicianMedia.type == MediaType.image,
        )
        .first()
        is not None
    )
    if not has_photo:
        missing_onboard.append("profile_image_url")
    if missing_onboard:
        from app.services.profile_validation import format_missing_fields

        raise HTTPException(
            status_code=400,
            detail=f"Completa tu perfil antes de enviarlo. Faltan: {format_missing_fields(missing_onboard)}",
        )

    # Si cumple todos los requisitos de publicación, se verifica y publica automáticamente;
    # de lo contrario permanece en borrador (FE3-04).
    if not auto_verify_musician_profile_if_complete(db, profile):
        profile.status = ProfileStatus.draft
    db.commit()
    db.refresh(profile)
    return _with_public_team(db, profile)


@router.get(
    "/musicians/{musician_id_or_slug}",
    response_model=MusicianProfilePublicOut,
    status_code=status.HTTP_200_OK,
)
def get_public_musician_profile(
    musician_id_or_slug: str,
    response: Response,
    db: Session = Depends(deps.get_db),
):
    response.headers["Cache-Control"] = "public, max-age=30"

    def _compute() -> dict:
        query = _published_musician_query(db)
        try:
            lookup_id = UUID(musician_id_or_slug)
        except ValueError:
            profile = query.filter(MusicianProfile.slug == musician_id_or_slug).first()
        else:
            profile = query.filter(MusicianProfile.id == lookup_id).first()

        if not profile or not is_musician_listed_publicly(db, profile):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Perfil no encontrado",
            )

        return _to_musician_public_out(db, profile).model_dump(mode="json")

    return get_or_set_json(
        make_cache_key("musician_public", musician_id_or_slug),
        30,
        _compute,
    )


# =========================
#      CONTRACTOR
# =========================

@router.get(
    "/contractors/{contractor_id}",
    response_model=ContractorProfilePublicOut,
    status_code=status.HTTP_200_OK,
)
def get_public_contractor_profile(
    contractor_id: UUID,
    db: Session = Depends(deps.get_db),
):
    profile = (
        db.query(ContractorProfile)
        .options(joinedload(ContractorProfile.user))
        .join(User)
        .filter(
            ContractorProfile.id == contractor_id,
            ContractorProfile.status.in_([ProfileStatus.published, ProfileStatus.draft]),
            User.is_verified.is_(True),
        )
        .first()
    )
    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Perfil no encontrado",
        )

    rec_rows = (
        db.query(ContractorRecommendation, MusicianProfile)
        .join(
            MusicianProfile,
            MusicianProfile.id == ContractorRecommendation.musician_id,
        )
        .filter(ContractorRecommendation.contractor_id == profile.id)
        .order_by(ContractorRecommendation.created_at.desc())
        .limit(30)
        .all()
    )
    recommendations = [
        ContractorPublicRecommendationOut(
            id=rec.id,
            rating=rec.rating,
            comment=rec.comment,
            musician_name=musician.stage_name,
            created_at=rec.created_at,
        )
        for rec, musician in rec_rows
    ]

    return ContractorProfilePublicOut(
        id=profile.id,
        fullname=profile.fullname or profile.user.fullname or "Cliente de Chivapp",
        bio=profile.bio,
        city=profile.city,
        rating_avg=float(profile.rating_avg) if profile.rating_avg is not None else None,
        rating_count=profile.rating_count,
        is_verified=profile.user.is_verified,
        recommendations=recommendations,
    )


@router.get(
    "/contractor/me",
    response_model=ContractorProfileOut,
    status_code=status.HTTP_200_OK,
)
def get_my_contractor_profile(
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    if current_user.role != UserRole.contractor:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo los contratistas pueden acceder a su perfil",
        )
    profile = _get_contractor_profile_or_404(db, current_user)
    if profile.status != ProfileStatus.published and auto_verify_contractor_profile_if_complete(db, profile):
        db.commit()
        db.refresh(profile)
    return profile


@router.get(
    "/contractor/me/status",
    response_model=ProfileValidationOut,
    status_code=status.HTTP_200_OK,
)
def get_my_contractor_profile_status(
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    if current_user.role != UserRole.contractor:
        raise HTTPException(status_code=403, detail="Solo los contratistas pueden acceder")
    profile = _get_contractor_profile_or_404(db, current_user)
    if profile.status != ProfileStatus.published and auto_verify_contractor_profile_if_complete(db, profile):
        db.commit()
        db.refresh(profile)
    return _validation_out(validate_contractor_profile(profile))


@router.post(
    "/contractor/submit",
    response_model=ContractorProfileOut,
    status_code=status.HTTP_200_OK,
)
def submit_contractor_profile(
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    if current_user.role != UserRole.contractor:
        raise HTTPException(status_code=403, detail="Solo los contratistas pueden enviar su perfil")

    profile = _get_contractor_profile_or_404(db, current_user)
    validation = validate_contractor_profile(profile)
    if not validation.can_submit:
        raise HTTPException(
            status_code=400,
            detail=f"Completa tu perfil antes de enviarlo. Faltan: {', '.join(validation.missing_fields)}",
        )

    now = datetime.utcnow()
    profile.status = ProfileStatus.published
    profile.submitted_at = profile.submitted_at or now
    profile.published_at = now
    profile.rejection_reason = None
    current_user.is_verified = True
    db.commit()
    db.refresh(profile)
    return profile


@router.post(
    "/contractor",
    response_model=ContractorProfileOut,
    status_code=status.HTTP_201_CREATED,
)
def create_contractor_profile(
    payload: ContractorProfileCreate,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    if current_user.role != UserRole.contractor:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo usuarios con rol 'contractor' pueden crear este perfil",
        )

    existing = (
        db.query(ContractorProfile)
        .filter(ContractorProfile.user_id == current_user.id)
        .first()
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El perfil de contratista ya existe. Debes actualizarlo.",
        )

    if payload.id_document_url:
        from app.services.uploads import assert_private_upload_owned
        assert_private_upload_owned(db, payload.id_document_url, current_user.id, "documento de identidad")

    profile = ContractorProfile(
        user_id=current_user.id,
        status=ProfileStatus.draft,
        bio=payload.bio,
        preferences=payload.preferences,
        document_type=payload.document_type,
        document_number=assert_document_number_unique(db, payload.document_number),
        address=payload.address,
        city=payload.city,
        id_document_url=payload.id_document_url,
    )

    db.add(profile)
    db.flush()
    auto_verify_contractor_profile_if_complete(db, profile)
    db.commit()
    db.refresh(profile)

    return profile


@router.put(
    "/contractor",
    response_model=ContractorProfileOut,
    status_code=status.HTTP_200_OK,
)
def update_contractor_profile(
    payload: ContractorProfileUpdate,
    current_user: User = Depends(deps.get_current_user),
    db: Session = Depends(deps.get_db),
):
    if current_user.role != UserRole.contractor:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo usuarios con rol 'contractor' pueden editar este perfil",
        )

    profile = _get_contractor_profile_or_404(db, current_user)

    updates = payload.model_dump(exclude_unset=True)

    if "username" in updates:
        raw_username = updates.pop("username")
        if raw_username is not None and raw_username.strip():
            normalized_username = assert_username_unique(
                db,
                raw_username,
                exclude_user_id=current_user.id,
            )
            current_user.username = normalized_username
        elif raw_username is not None:
            current_user.username = None

    fullname_changed = False
    if "fullname" in updates:
        raw_fullname = updates.pop("fullname")
        if raw_fullname is not None:
            clean_fullname = raw_fullname.strip()
            if len(clean_fullname) < 2:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="El nombre completo debe tener al menos 2 caracteres",
                )
            if (current_user.fullname or "").strip() != clean_fullname:
                fullname_changed = True
            current_user.fullname = clean_fullname

    if "phone" in updates:
        raw_phone = updates.pop("phone")
        if raw_phone is not None and raw_phone.strip():
            current_user.phone = assert_phone_unique(
                db,
                raw_phone,
                exclude_user_id=current_user.id,
            )
        elif raw_phone is not None:
            current_user.phone = None

    if "document_number" in updates:
        updates["document_number"] = assert_document_number_unique(
            db,
            updates.get("document_number"),
            exclude_profile_id=profile.id,
        )

    if updates.get("id_document_url"):
        from app.services.uploads import assert_private_upload_owned
        assert_private_upload_owned(db, updates["id_document_url"], current_user.id, "documento de identidad")

    demote_published_profile_if_changed(profile, updates)
    auto_verify_contractor_profile_if_complete(db, profile)

    db.commit()
    db.refresh(profile)

    return profile

