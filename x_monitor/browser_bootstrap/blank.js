'use strict';
// An inert local parsing operation. Never reads the monitored site or its session.
new DOMParser().parseFromString('<p>Local windowless initialisation</p>', 'text/html');
