1. Revisa que tengas permiso (desde donde corras kubectl, por ejemplo la terminal de tu notebook en PCAI):

kubectl auth can-i create secrets -n project-user-ernesto-garibay

Si dice yes, sigue. Si dice no, avísame y vemos otra ruta.

2. Crea el Secret sin pegar los tokens en ningún lado. Corre cada read solo, uno por uno, y pega el valor cuando te lo pida (no se ve en pantalla):

read -s -p "API Token del STT: " ASR_TOKEN; echo
read -s -p "API key de LiteLLM: " LLM_KEY; echo

Luego este bloque junto:

kubectl create secret generic call-analytics-credentials \
  -n project-user-ernesto-garibay \
  --from-literal=ASR_API_KEY="$ASR_TOKEN" \
  --from-literal=LLM_API_KEY="$LLM_KEY" \
  --dry-run=client -o yaml | kubectl apply -f -
unset ASR_TOKEN LLM_KEY

El --dry-run=client -o yaml | kubectl apply -f - sirve para que el mismo comando cree o actualice. Con create a secas, la segunda vez te marcaría que ya existe. Las llaves se llaman exactamente ASR_API_KEY y LLM_API_KEY porque son los nombres de variable que lee tu app, y el Deployment las va a cargar tal cual.

3. Verifica que quedó (muestra los nombres de las llaves y su tamaño, no los valores):

kubectl describe secret call-analytics-credentials -n project-user-ernesto-garibay