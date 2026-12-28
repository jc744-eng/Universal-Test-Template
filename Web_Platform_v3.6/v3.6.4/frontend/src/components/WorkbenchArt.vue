<template>
  <svg class="workbench-art" viewBox="0 0 520 254" aria-hidden="true" fill="none">
    <defs>
      <pattern id="bench-grid" width="109" height="54" patternUnits="userSpaceOnUse">
        <path d="M0 0 109 54M0 54 109 0" stroke="#9cbafc" stroke-opacity=".35" stroke-width=".9"/>
        <circle cx="54.5" cy="27" r="1.5" fill="#8daffc"/>
      </pattern>
      <linearGradient id="bench-glass" x2=".35" y2="1">
        <stop stop-color="white"/><stop offset="1" stop-color="#d5e7ff"/>
      </linearGradient>
      <linearGradient id="bench-edge">
        <stop stop-color="#84acff"/><stop offset=".5" stop-color="#5d8bff"/>
        <stop offset=".51" stop-color="#4270ee"/><stop offset="1" stop-color="#98bcff"/>
      </linearGradient>
      <linearGradient id="bench-blue" x1=".16" y1="0" x2=".85" y2="1">
        <stop stop-color="#80b7ff"/><stop offset=".45" stop-color="#3c79f6"/><stop offset="1" stop-color="#2852d6"/>
      </linearGradient>
      <linearGradient id="bench-check" x2=".2" y2="1">
        <stop stop-color="#3cdcbb"/><stop offset="1" stop-color="#04a888"/>
      </linearGradient>
      <filter id="bench-shadow" x="-.3" y="-.3" width="1.6" height="1.8">
        <feDropShadow dx="2" dy="10" stdDeviation="8" flood-color="#214eb5" flood-opacity=".18"/>
      </filter>
      <path id="bench-layer" d="M137 143q-9 5 1 10l128 64q10 5 20 0l126-64q10-5 0-10L285 80q-10-5-20 0Z"/>
    </defs>
    <path d="M2 0H520V254H2Z" fill="url(#bench-grid)" opacity=".66"/>
    <g stroke="#8badfa" stroke-width="1.5" stroke-linejoin="round">
      <path d="m54 132 66 33 42-20M401 141l50-24V94M325 188l57 29 76-37M181 175l-82 41" stroke-dasharray="4 5"/>
      <path d="M57 86l68 34 79-40M353 65l50 24 76-37"/>
      <g fill="white" stroke-width="3"><circle cx="57" cy="86" r="4"/><circle cx="382" cy="217" r="4"/><circle cx="99" cy="216" r="4"/><circle cx="479" cy="52" r="4"/></g>
    </g>
    <g filter="url(#bench-shadow)">
      <use href="#bench-layer" y="14" fill="url(#bench-edge)" stroke="#789fff"/>
      <use href="#bench-layer" y="10" fill="#bbd5ff" stroke="#eff8ff" stroke-width="2"/>
      <use href="#bench-layer" y="-1" fill="url(#bench-edge)" stroke="#799aff"/>
      <use href="#bench-layer" y="-7" fill="url(#bench-glass)" stroke="white" stroke-width="2.4"/>
      <use href="#bench-layer" transform="translate(50 20) scale(.82)" fill="#d9e8ff" stroke="#bad0ff"/>
    </g>
    <g transform="matrix(.96 .37 0 1 175 16)" filter="url(#bench-shadow)">
      <rect x="7" y="-5" width="142" height="106" rx="12" fill="#b1ccff" stroke="#e1edff" stroke-width="2"/>
      <rect width="142" height="106" rx="12" fill="url(#bench-blue)" stroke="#fff" stroke-width="2.5"/>
      <path d="M2 24H140" stroke="white" stroke-opacity=".4"/>
      <circle cx="15" cy="12" r="3" fill="white"/>
      <circle cx="26" cy="12" r="3" fill="#bfecff"/>
      <circle cx="37" cy="12" r="3" fill="#93ffdc"/>
      <path d="M44 46 25 64l19 17m52-35 19 18-19 17M78 39 62 89" stroke="white" stroke-linecap="round" stroke-linejoin="round" stroke-width="7"/>
    </g>
    <g transform="matrix(.88 -.38 0 1 334 63)" filter="url(#bench-shadow)">
      <rect x="-4" y="-2" width="90" height="79" rx="10" fill="#83b4f9" stroke="#ccdeff"/>
      <rect width="90" height="79" rx="10" fill="url(#bench-glass)" stroke="white" stroke-width="2"/>
      <path d="M15 16H53M15 63H75" stroke="#adc7fc" stroke-width="4" stroke-linecap="round"/>
      <path d="m16 50 16-12 14 7 24-18" stroke="#3c77ff" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>
      <circle cx="70" cy="27" r="4.5" fill="#3c77ff" stroke="white" stroke-width="2"/>
    </g>
    <g filter="url(#bench-shadow)">
      <circle cx="319" cy="157" r="32" fill="#1c80a5"/>
      <circle cx="323" cy="155" r="32" fill="url(#bench-check)" stroke="white" stroke-width="4"/>
      <path d="m309 155 10 10 18-21" stroke="white" stroke-width="6" stroke-linecap="round" stroke-linejoin="round"/>
    </g>
    <path d="M129 44v19m-9-9h18M450 140v14m-7-7h14M244 219v11m-5.5-5.5h11" stroke="#6f9aff" stroke-width="3" stroke-linecap="round"/>
    <circle cx="397" cy="28" r="4" fill="#7bafff"/><circle cx="118" cy="132" r="4" fill="#28c8af"/>
  </svg>
</template>
