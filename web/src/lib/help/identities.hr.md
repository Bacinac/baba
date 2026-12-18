BABA uspoređuje lice s referentnim fotografijama koje ste dodali. Osobu može imenovati samo ako je lice dovoljno veliko i jasno te se pouzdano razlikuje od ostalih upisanih osoba.

## Lice i tijelo

- **Lice** mora imati barem 60 piksela na kraćoj strani. Ako se pojavi u jednom dijelu neprekinutog posjeta, BABA može povezati ime s cijelim posjetom.
- **Izgled tijela** pomaže u praćenju osobe koja se okrenula ili sjela. Slične anonimne snimke mogu se grupirati. Sama sličnost odjeće ili tijela ne dodjeljuje ime.

## Imenovanje i referentne fotografije

Osobu imenuješ tako da joj priložiš referentne fotografije. Što više raznolikih, imenovanih fotki po osobi, to pouzdanije prepoznavanje. BABA ih uvozi iz **OPUS · Libraryja** (obiteljska fotobiblioteka; osoba iz biblioteke postaje identitet jednim potezom) ili iz **Immicha** — u oba slučaja uvozi se **piksel, nikad tuđi vektor**: svaka fotografija se ponovno ugradi BABA-inim modelom da padne u isti prostor kao snimke s kamera.

Ljubimci se prepoznaju **preko tijela** (referentne fotke enrollane s pojedinačnih slika); ljudi se imenuju **licem**; vozila prije svega **tablicom** (dolje).

## Vozila: tablica je dokaz, izgled je mišljenje

Vozilo se izgledom prepoznaje slabo — „tamni karavan odozgo” opisuje pola ulice. Zato za vozila postoji jači signal: **registarska tablica**, koju BABA čita sa snimke dok se auto kreće prilazom. Tablica je jedini pravi dokaz identiteta vozila i zato **pobjeđuje svaki zaključak po izgledu** — čak i obrnuto: čisto pročitana tablica koja ne pripada nikome upisanom *skida* ime koje je izgled pogrešno dodijelio.

Upiši tablicu vozilu na njegovoj stranici identiteta i svaki sljedeći dolazak imenuje se od prvog čitanja — vrijedi i za goste.

## Parkirna mjesta

Nacrtaš li scensku regiju s imenom mjesta (P1, P2…), BABA vodi **registar zauzetosti**: mjesto se otvara čim auto stane, a tko je u njemu odlučuje se po tome gdje je stao — imenuje se čim mu se pročita tablica, s dokazom (tablica / izgled / neutvrđeno). „Zauzeto — nepoznato vozilo” je legitiman zapis: bolje pošteno prazno polje nego ime koje se ne može obraniti. **Jedan auto drži najviše jedno mjesto**, a zatvorene epizode daju povijest — tko je bio parkiran, od kada, koliko dugo.

## Boravci (osobe)

Za imenovane osobe BABA vodi **epizode boravka**: tko je na kojoj kameri, od kada, dokad. Epizoda se otvara tek kad prepoznavanje *potraje* (jedan slučajni kadar nije osoba), a zatvara tek kad osoba dokazano ode — viđena je drugdje, kamera je ostala bez ijedne osobe, ili je otišla vlastitim autom (vozilo se može vezati uz vlasnika). Smrt tracka nikad ne zatvara boravak: tracker gubi i nepomičnu osobu, a to nije odlazak. Na stranici identiteta to je sekcija **Boravci**.

## Vrsta pobjeđuje detektor

Detektor je COCO-treniran i zna pogriješiti klasu — robotska kosilica čita kao „pas”, mačka kao „pas”. Zato identitet nosi **vrstu** kao zasebnu os: kad je subjekt jednom vezan uz identitet, njegova vrsta (pas/mačka/vozilo/uređaj) pobjeđuje ono što detektor kaže na pojedinom kadru. Preimenovanje trackova ne bi pomoglo — sljedeći kadar opet zamijeni; identitet je taj koji zna što subjekt *jest*.

## Cijena licenčne čistoće

Permisivni embedderi (koje smijemo isporučiti komercijalno) na nadzornim licima pri slabom svjetlu daju slab signal. Za privatne deployove to se rješava „donesi svoj model” (BYOM), gdje priložiš jači model na vlastitu odgovornost. Prag poklapanja lica podešava se u Postavke → Prepoznavanje lica.

---

Povezano: [Kako BABA vidi](/help/how-baba-sees), [Ugađanje](/help/tuning).
