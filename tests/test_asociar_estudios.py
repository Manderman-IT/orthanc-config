"""python3 -m unittest discover tests — Orthanc y la API simulados, sin red."""
import json
import os
import sys
import types
import unittest
from datetime import datetime, timezone


class OrthancException(Exception):
    pass


class OrthancFalso(types.ModuleType):
    OrthancException = OrthancException
    ErrorCode = types.SimpleNamespace(UNKNOWN_RESOURCE=17, INEXISTENT_ITEM=7)
    ChangeType = types.SimpleNamespace(NEW_SERIES=1, ORTHANC_STARTED=2, ORTHANC_STOPPED=3)

    def __init__(self):
        super().__init__('orthanc')
        self.reiniciar()

    def reiniciar(self):
        self.estudios, self.etiquetas, self.log = {}, {}, []

    def LogWarning(self, m): self.log.append(m)
    LogError = LogWarning

    def RestApiGet(self, uri):
        p = uri.strip('/').split('/')
        if p[0] == 'series':
            return json.dumps({'ParentStudy': p[1].split('.')[0]})
        if p[1] not in self.estudios:
            raise OrthancException(17, 'Unknown resource')
        e = self.estudios[p[1]]
        return json.dumps([{'MainDicomTags': {'Modality': m}} for m in e['mods']] if len(p) == 3 else e['info'])

    def RestApiPut(self, uri, _b):
        p = uri.split('/'); self.etiquetas.setdefault(p[2], set()).add(p[4])

    def RestApiDelete(self, uri):
        p = uri.split('/'); self.etiquetas.setdefault(p[2], set()).discard(p[4])

    def RestApiPost(self, _uri, cuerpo):
        q = json.loads(cuerpo)
        ids = sorted(i for i, e in self.etiquetas.items() if q['Labels'][0] in e)
        return json.dumps(ids[q['Since']:q['Since'] + q['Limit']])


falso = sys.modules['orthanc'] = OrthancFalso()
os.environ.pop('PREDIGMA_API_URL', None)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'config', 'orthanc', 'scripts'))
import asociar_estudios as ae  # noqa: E402

AHORA = 1_800_000_000
DOC = '30111222'


class Pruebas(unittest.TestCase):
    def setUp(self):
        falso.reiniciar()
        self.reloj, self.avisos, self.respuestas = AHORA, [], {}
        self.a = self.nuevo()

    def nuevo(self):
        def avisar(_url, _clave, datos):
            self.avisos.append(datos)
            r = self.respuestas.get(datos['Modality'], (200, 'ok'))
            if isinstance(r, Exception):
                raise r
            return r
        return ae.Asociador('http://api', 'k', avisar=avisar, ahora=lambda: self.reloj)

    def llega(self, id='e1', mods=('CR',), estable=True, doc=DOC, fecha='20261230'):
        falso.estudios[id] = {'mods': list(mods), 'info': {
            'IsStable': estable,
            'LastUpdate': datetime.fromtimestamp(self.reloj, timezone.utc).strftime('%Y%m%dT%H%M%S'),
            'MainDicomTags': {'StudyInstanceUID': '1.2.' + id, 'StudyDate': fecha},
            'PatientMainDicomTags': {'PatientID': doc}}}
        for i, _ in enumerate(mods):
            self.a.serie_nueva('%s.%d' % (id, i))

    def etiquetas(self, id='e1'):
        return falso.etiquetas.get(id, set())

    def test_avisa_una_vez_por_estudio_completo(self):
        self.llega(mods=('CR', 'CR', 'SR'), doc=' %s ' % DOC)
        self.a.revisar(); self.a.revisar()
        self.assertEqual(self.avisos, [{'StudyInstanceUID': '1.2.e1', 'patientID': DOC,
                                        'StudyDate': '2026-12-30', 'Modality': 'CR'}])
        self.assertEqual(self.etiquetas(), set())

    def test_no_avisa_hasta_que_este_completo(self):
        self.llega(estable=False)
        self.a.revisar()
        self.assertEqual(self.avisos, [])
        falso.estudios['e1']['info']['IsStable'] = True
        self.a.revisar()
        self.assertEqual(len(self.avisos), 1)

    def test_un_aviso_por_modalidad(self):
        self.llega(mods=('MG', 'CR'))
        self.a.revisar()
        self.assertEqual([x['Modality'] for x in self.avisos], ['CR', 'MG'])

    def test_api_caida_se_asocia_al_volver_aunque_pase_el_plazo(self):
        self.respuestas['CR'] = ae.ApiNoDisponible('URLError')
        for i in range(3):
            self.llega('e%d' % i)
        self.a.revisar()
        self.assertEqual(len(self.avisos), 1, 'con la API caída no se insiste con el resto')
        self.a.revisar()
        self.assertEqual(len(self.avisos), 1, 'espera antes de volver a probar')
        self.respuestas.clear(); self.reloj += 10 * 24 * 3600
        self.a.revisar()
        self.assertEqual(len(self.avisos), 4)
        self.assertEqual(self.a.cola, {})

    def test_reinicio_retoma_los_pendientes_con_mas_de_una_pagina(self):
        for i in range(ae.PAGINA * 2 + 1):
            self.llega('e%d' % i)
        self.a = self.nuevo()
        self.a.recuperar(); self.a.revisar()
        self.assertEqual(len(self.avisos), ae.PAGINA * 2 + 1)

    def test_informe_que_se_carga_despues(self):
        self.respuestas['CR'] = (404, 'No se encontró un informe válido para asociar')
        self.llega()
        self.a.revisar()
        self.assertEqual(self.etiquetas(), {ae.PENDIENTE})
        self.respuestas.clear(); self.reloj += ae.ESPERAS[0]
        self.a.revisar()
        self.assertEqual(self.etiquetas(), set())

    def test_sin_informe_pasado_el_plazo_queda_fallida(self):
        self.respuestas['CR'] = (404, 'Paciente no encontrado')
        self.llega()
        for _ in range(100):
            self.a.revisar(); self.reloj += 3600
        self.assertEqual(self.etiquetas(), {ae.FALLIDA})
        self.assertLess(len(self.avisos), 20)
        self.assertEqual(len(falso.log), 2, 'no repite el mismo motivo en cada intento')

    def test_una_modalidad_asociada_y_otra_sin_informe_no_es_falla(self):
        self.respuestas['MG'] = (404, 'x')
        self.llega(mods=('CR', 'MG'))
        self.a.revisar(); self.reloj += ae.PLAZO_SIN_INFORME + 60; self.a.revisar()
        self.assertEqual(self.etiquetas(), set())
        self.assertEqual([x['Modality'] for x in self.avisos], ['CR', 'MG', 'MG'])

    def test_ya_asociado_por_el_otro_servidor(self):
        self.respuestas['CR'] = (409, 'x')
        self.llega(); self.a.revisar()
        self.assertEqual(self.etiquetas(), set())

    def test_datos_invalidos_no_se_reintentan(self):
        self.llega('a', doc=''); self.llega('b', fecha='')
        self.respuestas['CR'] = (400, 'x'); self.llega('c')
        self.a.revisar()
        self.assertEqual(len(self.avisos), 1)
        for id in 'abc':
            self.assertEqual(self.etiquetas(id), {ae.FALLIDA})

    def test_serie_que_llega_mientras_se_avisa_no_se_pierde(self):
        self.llega()
        original = self.a.avisar
        def avisar(*x):
            self.a.avisar = original
            falso.estudios['e1']['mods'].append('MG'); self.a.serie_nueva('e1.9')
            return original(*x)
        self.a.avisar = avisar
        self.a.revisar()
        self.assertEqual(self.etiquetas(), {ae.PENDIENTE})
        self.a.revisar()
        self.assertIn('MG', [x['Modality'] for x in self.avisos])
        self.assertEqual(self.etiquetas(), set())

    def test_estudio_borrado(self):
        self.llega(); falso.estudios.clear()
        self.a.revisar()
        self.assertEqual(self.a.cola, {})

    def test_el_log_no_tiene_datos_del_paciente(self):
        for i, r in enumerate([(200, 'ok'), (404, 'x'), (409, 'x'), (400, 'x'), (500, 'x')]):
            self.respuestas['CR'] = r; self.llega('e%d' % i); self.a.revisar()
        self.assertTrue(falso.log)
        self.assertNotIn(DOC, '\n'.join(falso.log))


if __name__ == '__main__':
    unittest.main()
