"""Avisa a la API de Predigma 360 cuando llega un estudio, para asociarlo a su informe.

Cada serie nueva marca su estudio con la etiqueta `asociacion-pendiente`. Cuando el
estudio está completo (estable) se avisa a la API, una vez por modalidad. La etiqueta se
guarda en la base de Orthanc: si la API no responde o Orthanc se reinicia, el aviso no se
pierde. Si no se pudo asociar, queda la etiqueta `asociacion-fallida`.

Configuración, por variables de entorno (sin ellas no hace nada):
  PREDIGMA_API_URL   URL base de la API, sin /api
  PREDIGMA_API_KEY   clave que se envía en x-api-key

El log lleva el estudio y el motivo, nunca datos del paciente.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

import orthanc

PENDIENTE = 'asociacion-pendiente'
FALLIDA = 'asociacion-fallida'

# Series que acompañan a las imágenes: ningún informe se hace sobre ellas
SIN_INFORME = {'SR', 'PR', 'KO', 'DOC', 'SEG', 'REG', 'FID', 'AU'}

REVISAR_CADA = 15                         # segundos
TIMEOUT_API = 15
ESPERAS = [300, 900, 3600, 6 * 3600]      # entre reintentos de un estudio; repite la última
PLAZO_SIN_INFORME = 3 * 24 * 3600         # cuánto se espera a que se cargue el informe
ESPERA_API_MAX = 600
PAGINA = 100


class ApiNoDisponible(Exception):
    """La API no puede atender ningún aviso: hay que esperar, no descartar."""


class SinRedireccion(urllib.request.HTTPRedirectHandler):
    # Seguir una redirección mandaría la clave a otra dirección
    def redirect_request(self, *args, **kwargs):
        return None


def avisar(url, clave, datos):
    """Devuelve (código HTTP, mensaje). Lanza ApiNoDisponible si no hay respuesta útil."""
    pedido = urllib.request.Request(
        url.rstrip('/') + '/api/orthanc/associate-study',
        data=json.dumps(datos).encode(),
        headers={'Content-Type': 'application/json', 'x-api-key': clave},
        method='POST')
    try:
        with urllib.request.build_opener(SinRedireccion).open(pedido, timeout=TIMEOUT_API) as r:
            codigo, cuerpo = r.status, r.read()
    except urllib.error.HTTPError as e:
        codigo, cuerpo = e.code, e.read()
    except Exception as e:
        raise ApiNoDisponible(type(e).__name__)

    try:
        respuesta = json.loads(cuerpo)
    except ValueError:
        respuesta = None
    # Un proxy o una URL mal puesta también contestan: sólo vale la respuesta de la API
    if not isinstance(respuesta, dict) or codigo in (401, 403, 429, 502, 503, 504):
        raise ApiNoDisponible('HTTP %d' % codigo)
    if codigo == 200 and respuesta.get('success') is not True:
        raise ApiNoDisponible('respuesta inesperada')
    # `error` trae el documento del paciente; `message` es un texto fijo
    return codigo, str(respuesta.get('message', ''))


class Asociador:
    def __init__(self, url, clave, avisar=avisar, ahora=time.time):
        self.url, self.clave, self.avisar, self.ahora = url, clave, avisar, ahora
        self.cola = {}
        self.candado = threading.Lock()
        self.detener = threading.Event()
        self.pausa_hasta = 0
        self.pausa = 0

    # --- Orthanc ---------------------------------------------------------------

    def _get(self, uri):
        return json.loads(orthanc.RestApiGet(uri))

    def _etiquetar(self, estudio, etiqueta):
        orthanc.RestApiPut('/studies/%s/labels/%s' % (estudio, etiqueta), b'')

    def _desetiquetar(self, estudio, etiqueta):
        orthanc.RestApiDelete('/studies/%s/labels/%s' % (estudio, etiqueta))

    def serie_nueva(self, serie):
        estudio = self._get('/series/%s' % serie)['ParentStudy']
        with self.candado:
            self._etiquetar(estudio, PENDIENTE)
            self._desetiquetar(estudio, FALLIDA)
            self.cola[estudio] = self._entrada()

    def _entrada(self):
        return {'intentos': 0, 'proximo': 0, 'resueltas': set(), 'motivo': None}

    def recuperar(self):
        """Retoma los pendientes que quedaron de antes de reiniciar."""
        desde = 0
        while True:
            ids = json.loads(orthanc.RestApiPost('/tools/find', json.dumps({
                'Level': 'Study', 'Query': {}, 'Labels': [PENDIENTE],
                'Since': desde, 'Limit': PAGINA})))
            with self.candado:
                for estudio in ids:
                    self.cola.setdefault(estudio, self._entrada())
            if len(ids) < PAGINA:
                break
            desde += len(ids)
        if self.cola:
            orthanc.LogWarning('Asociación: %d estudios pendientes' % len(self.cola))

    # --- Avisos ----------------------------------------------------------------

    def revisar(self):
        """Una pasada por los pendientes."""
        if self.ahora() < self.pausa_hasta:
            return
        for estudio, entrada in list(self.cola.items()):
            if self.detener.is_set():
                return
            if self.ahora() < entrada['proximo']:
                continue
            try:
                self._procesar(estudio, entrada)
                self.pausa = 0
            except ApiNoDisponible as e:
                self.pausa = min(max(self.pausa * 2, 60), ESPERA_API_MAX)
                self.pausa_hasta = self.ahora() + self.pausa
                orthanc.LogError('Asociación: la API no está disponible (%s); quedan %d estudios '
                                 'pendientes, se reintenta en %d s' % (e, len(self.cola), self.pausa))
                return
            except orthanc.OrthancException as e:
                if e.args and e.args[0] in (orthanc.ErrorCode.UNKNOWN_RESOURCE,
                                            orthanc.ErrorCode.INEXISTENT_ITEM):
                    with self.candado:
                        self.cola.pop(estudio, None)      # se borró el estudio
                else:
                    self._postergar(estudio, entrada, 'error de Orthanc')

    def _procesar(self, estudio, entrada):
        info = self._get('/studies/%s' % estudio)
        if not info.get('IsStable', True):
            return

        tags = info['MainDicomTags']
        uid = tags.get('StudyInstanceUID', '').strip()
        documento = info.get('PatientMainDicomTags', {}).get('PatientID', '').strip()
        fecha = tags.get('StudyDate', '').strip()
        modalidades = {s['MainDicomTags'].get('Modality', '').strip()
                       for s in self._get('/studies/%s/series' % estudio)} - SIN_INFORME - {''}

        if not modalidades:
            return self._terminar(estudio, entrada, uid, 'sin series con modalidad para informar')
        if not documento:
            return self._terminar(estudio, entrada, uid, 'sin documento del paciente', FALLIDA)
        if len(fecha) != 8 or not fecha.isdigit():
            return self._terminar(estudio, entrada, uid, 'sin fecha válida', FALLIDA)

        motivos, reintentar = [], False
        for modalidad in sorted(modalidades - entrada['resueltas']):
            codigo, mensaje = self.avisar(self.url, self.clave, {
                'StudyInstanceUID': uid,
                'patientID': documento,
                'StudyDate': '%s-%s-%s' % (fecha[:4], fecha[4:6], fecha[6:]),
                'Modality': modalidad})
            if codigo in (200, 409):              # 409: ya estaba asociado
                entrada['resueltas'].add(modalidad)
                orthanc.LogWarning('Asociación: estudio %s, %s: %s' % (
                    uid, modalidad, 'asociado' if codigo == 200 else 'ya estaba asociado'))
                continue
            motivos.append('%s: HTTP %d %s' % (modalidad, codigo, mensaje))
            # 404: el informe puede cargarse después que las imágenes
            reintentar |= codigo >= 500 or (codigo == 404 and not self._vencido(info))

        motivo = '; '.join(motivos)
        if reintentar:
            self._postergar(estudio, entrada, motivo, uid)
        else:
            self._terminar(estudio, entrada, uid, motivo,
                           FALLIDA if motivos and not entrada['resueltas'] else None)

    def _vencido(self, info):
        try:
            recibido = datetime.strptime(info['LastUpdate'], '%Y%m%dT%H%M%S')
        except (KeyError, ValueError):
            return False
        return self.ahora() - recibido.replace(tzinfo=timezone.utc).timestamp() > PLAZO_SIN_INFORME

    def _postergar(self, estudio, entrada, motivo, uid=None):
        espera = ESPERAS[min(entrada['intentos'], len(ESPERAS) - 1)]
        entrada['intentos'] += 1
        entrada['proximo'] = self.ahora() + espera
        if motivo != entrada['motivo']:           # el mismo motivo se registra una sola vez
            entrada['motivo'] = motivo
            orthanc.LogWarning('Asociación: estudio %s pendiente: %s' % (uid or estudio, motivo))

    def _terminar(self, estudio, entrada, uid, motivo, etiqueta=None):
        with self.candado:
            # Si llegó otra serie mientras se avisaba, el estudio sigue pendiente
            if self.cola.get(estudio) is not entrada:
                return
            if etiqueta:
                self._etiquetar(estudio, etiqueta)
            self._desetiquetar(estudio, PENDIENTE)
            del self.cola[estudio]
        if motivo:
            registrar = orthanc.LogError if etiqueta else orthanc.LogWarning
            registrar('Asociación: estudio %s, no se reintenta: %s' % (uid or estudio, motivo))

    # --- Hilo ------------------------------------------------------------------

    def correr(self):
        recuperado = False
        while not self.detener.is_set():
            try:
                if not recuperado:
                    self.recuperar()
                    recuperado = True
                self.revisar()
            except Exception as e:                # el hilo no puede morir
                orthanc.LogError('Asociación: error inesperado (%s)' % type(e).__name__)
            self.detener.wait(REVISAR_CADA)


def iniciar():
    url = os.environ.get('PREDIGMA_API_URL', '').strip()
    clave = os.environ.get('PREDIGMA_API_KEY', '').strip()
    if not url or not clave:
        orthanc.LogWarning('Asociación desactivada: falta PREDIGMA_API_URL o PREDIGMA_API_KEY')
        return
    asociador = Asociador(url, clave)
    hilo = threading.Thread(target=asociador.correr, daemon=True)

    def al_cambiar(tipo, _nivel, recurso):
        if tipo == orthanc.ChangeType.NEW_SERIES:
            try:
                asociador.serie_nueva(recurso)
            except Exception as e:
                orthanc.LogError('Asociación: no se pudo marcar la serie %s (%s)' % (recurso, type(e).__name__))
        elif tipo == orthanc.ChangeType.ORTHANC_STARTED:
            hilo.start()
        elif tipo == orthanc.ChangeType.ORTHANC_STOPPED:
            asociador.detener.set()
            if hilo.is_alive():
                hilo.join(TIMEOUT_API + 5)

    orthanc.RegisterOnChangeCallback(al_cambiar)
    orthanc.LogWarning('Asociación activa')


iniciar()
