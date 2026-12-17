"""Traduce errores tecnicos a pistas de que revisar."""


def _chain_text(exc: BaseException) -> str:
    """Junta el texto del error y de las causas que lo originaron."""
    parts = []
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        parts.append(f"{type(exc).__name__}: {exc}")
        exc = exc.__cause__ or exc.__context__
    return " | ".join(parts)


def explain_error(exc: BaseException) -> str:
    text = _chain_text(exc)
    low = text.lower()
    if "certificate_verify_failed" in low or "certificate verify failed" in low:
        return ("Python no confia en el certificado de PCAI. Monta el certificado raiz "
                "en el contenedor y define CA_BUNDLE con su ruta.")
    if "authenticationerror" in low or "401" in low:
        return ("Token rechazado. Revisa que sea el API Token de ESTE endpoint "
                "(cada modelo tiene el suyo) y que el modelo este encendido.")
    if "permissiondenied" in low or "403" in low:
        return "Acceso denegado (403). Puede ser el token o una politica de acceso del endpoint."
    if "notfounderror" in low or "404" in low:
        return "No se encontro la ruta o el modelo. Revisa que la URL termine en /v1 y que el nombre del modelo sea exacto."
    if "timeout" in low:
        return ("Se acabo el tiempo. Si el modelo estaba apagado, esta arrancando (cold start): "
                "vuelve a probar en un minuto o sube TIMEOUT_S.")
    if "connecterror" in low or "apiconnectionerror" in low or "connection error" in low:
        return "No se llego al servidor. Revisa la URL, la VPN y el DNS."
    return ""
