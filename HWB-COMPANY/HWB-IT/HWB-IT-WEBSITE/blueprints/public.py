"""
SigmaFidelity™ Public Marketing, Service Directory, and Quote Engine Blueprint
Standard: HWB-QMS-7.6 Backend Architecture and Enterprise Standards SOP
Custodians: George (Systems Architect) & Lauri Tells (VP of Marketing)
"""

import os
import re
import json
import urllib.parse
import requests
from datetime import datetime, datetime as dt_cls, timezone
from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, current_app, send_from_directory, jsonify
from werkzeug.exceptions import HTTPException
from werkzeug.utils import secure_filename
from flask_login import login_required, current_user
from core.services.database import get_db
from core.services.sanitizer import clean_phone, clean_email, clean_city, extract_phone_digits, is_valid_nanp_phone
from core.services.rate_limiter import rate_limit
from core.services.bot_defense import (
    evaluate_bot_defense,
    generate_lead_update_token,
    validate_lead_update_token,
)
from core.services.task_queue import task_queue
from core.services.notification_service import dispatch_lead_notifications
from core.services.security_logger import log_security_event, extract_client_ip

public_bp = Blueprint('public', __name__)

LOCATIONS_DATA = {
    'mckinney': {
        'name': 'McKinney',
        'county': 'Collin County',
        'zip_codes': ['75069', '75070', '75071', '75072'],
        'corridors': ['Craig Ranch Corporate Center', 'SH-121 Sam Rayburn Tollway', 'US-75 Central Expressway', 'Historic Downtown McKinney', 'McKinney National Airport Industrial Park'],
        'title': 'Commercial Cleaning & Janitorial in McKinney, TX | HWB Cleaning',
        'h1': 'Commercial Cleaning & Janitorial Services in McKinney, TX',
        'meta_desc': 'Nightly office janitorial, daycare sanitization, floor waxing, and 3-phase post-construction cleanup across McKinney, TX and Collin County. Get a quote.',
        'desc': 'HWB Cleaning Services LLC delivers rapid local supervisor dispatch, nightly commercial janitorial, medical clinic disinfection, and 3-phase post-construction cleanup across Craig Ranch, SH-121, US-75, and McKinney industrial parks.',
        'faqs': [
            {
                'q': 'What areas of McKinney, TX does HWB Cleaning Services LLC cover?',
                'a': 'HWB Cleaning Services LLC serves commercial facilities throughout McKinney, TX across ZIP codes 75069, 75070, 75071, and 75072 (phone +1-214-586-0257), with local field supervisors covering Craig Ranch, SH-121, US-75, and Historic Downtown McKinney.'
            },
            {
                'q': 'What types of commercial buildings does HWB clean in McKinney?',
                'a': 'HWB Cleaning Services LLC cleans corporate offices in Craig Ranch, medical and dental clinics along SH-121 and Eldorado Parkway, child care centers and private schools, industrial warehouses near McKinney National Airport, and new commercial construction projects.'
            },
            {
                'q': 'How is commercial office cleaning priced in McKinney, TX?',
                'a': 'HWB Cleaning does not use one-size-fits-all square-foot rates. Because local Collin County supervisors cover McKinney daily, a supervisor meets on-site for a walkthrough to review the offices, restrooms, floors, and weekly schedule, and a clear written quote will be provided.'
            }
        ]
    },
    'frisco': {
        'name': 'Frisco',
        'county': 'Collin & Denton Counties',
        'zip_codes': ['75033', '75034', '75035', '75036'],
        'corridors': ['Hall Park', 'The Star & Frisco Station', 'Dallas North Tollway Corridor', 'PGA Parkway & Fields', 'SH-121 & Stonebriar District'],
        'title': 'Commercial Cleaning & Janitorial in Frisco, TX | HWB Cleaning',
        'h1': 'Commercial Cleaning & Janitorial Services in Frisco, TX',
        'meta_desc': 'Reliable office cleaning, medical clinic sanitization, daycare cleaning, and post-construction cleanup in Frisco, TX (Hall Park, The Star & DNT).',
        'desc': 'Supporting fast-growing corporate campuses in Hall Park and Frisco Station, medical offices along the Dallas North Tollway, private academies, and new retail build-outs near PGA Parkway with background-checked nightly crews and day porters.',
        'faqs': [
            {
                'q': 'Does HWB provide commercial cleaning for Hall Park and Dallas North Tollway offices in Frisco?',
                'a': 'Yes. HWB Cleaning Services LLC provides nightly janitorial, day porter staffing, carpet extraction, and hard-floor care for Class-A office suites, medical plazas, and corporate campuses throughout Hall Park, Frisco Station, Stonebriar, and the Dallas North Tollway corridor (75034, 75035).'
            },
            {
                'q': 'Does HWB handle 3-phase post-construction cleanup for new builds in Frisco, TX?',
                'a': 'Yes. Backed by HWB’s in-house Safety Department, PPE and PIT-trained construction cleaning crews execute Rough Clean, Final Detail Clean, and Final Touch-Up for General Contractors building medical offices, schools, retail centers, and corporate finish-outs across Frisco.'
            },
            {
                'q': 'Are HWB cleaning crews background-checked for Frisco schools and medical clinics?',
                'a': 'Every technician is vetted, badged, and trained in the 4-color microfiber cloth system and safe disinfection procedures suitable for Frisco pediatric clinics, dental offices, and private schools.'
            }
        ]
    },
    'plano': {
        'name': 'Plano',
        'county': 'Collin County',
        'zip_codes': ['75023', '75024', '75025', '75074', '75075', '75093'],
        'corridors': ['Legacy West & Legacy Town Center', 'Granite Park', 'President George Bush Turnpike (PGBT)', 'US-75 Central Expressway', 'East Plano Industrial & Research District'],
        'title': 'Commercial Cleaning & Janitorial in Plano, TX | HWB Cleaning',
        'h1': 'Commercial Cleaning & Janitorial Services in Plano, TX',
        'meta_desc': 'Commercial office cleaning, day porters, VCT floor care, and post-construction cleanup in Plano, TX (Legacy West, Granite Park & US-75). Get a quote.',
        'desc': 'Delivering enterprise-grade nightly janitorial, day porter coverage, and specialty floor restoration for corporate headquarters in Legacy West and Granite Park, medical plazas along Preston Road, and light industrial facilities in East Plano.',
        'faqs': [
            {
                'q': 'Which Plano commercial districts does HWB Cleaning Services LLC cover?',
                'a': 'HWB Cleaning Services LLC serves all of Plano including Legacy West, Granite Park, Legacy Business Park (75024, 75093), Central Plano along Preston Road and Coit Road (75023, 75025, 75075), and East Plano technology and industrial corridors along US-75 and Plano Parkway (75074).'
            },
            {
                'q': 'Can HWB provide both daytime porters and nightly janitorial crews for Plano office buildings?',
                'a': 'Yes. HWB staffs uniformed Day Porters for high-traffic lobbies, restrooms, and conference room resets during business hours, paired with after-hours Night Crews for full trash removal, HEPA vacuuming, and clinical restroom sanitization.'
            },
            {
                'q': 'What specialty floor care services are available in Plano, TX?',
                'a': 'HWB provides VCT tile stripping, sealing, and 4-coat waxing, high-speed burnishing, natural stone and terrazzo polishing, ceramic tile and grout scrubbing, and commercial hot-water carpet extraction.'
            }
        ]
    },
    'dallas': {
        'name': 'Dallas',
        'county': 'Dallas County',
        'zip_codes': ['75201', '75202', '75204', '75207', '75219', '75234', '75240', '75243', '75247', '75287'],
        'corridors': ['Downtown & Uptown Dallas', 'Stemmons Corridor & Design District', 'Southwestern Medical District', 'LBJ Freeway (I-635) & Galleria', 'North Central Expressway (US-75)'],
        'title': 'Commercial Cleaning & Janitorial in Dallas, TX | HWB Cleaning',
        'h1': 'Commercial Cleaning & Janitorial Services in Dallas, TX',
        'meta_desc': 'OSHA-compliant commercial cleaning, nightly office janitorial, warehouse floor scrubbing, and 3-phase post-construction cleanup in Dallas, TX. Request a quote.',
        'desc': 'Serving multi-tenant office towers, medical clinics, private schools, and distribution centers across Downtown and Uptown Dallas, the Stemmons Corridor, the Medical District, LBJ Freeway, and North Dallas with written room checklists and insured crews.',
        'faqs': [
            {
                'q': 'What areas of Dallas does HWB Cleaning Services LLC cover?',
                'a': 'HWB Cleaning Services LLC covers Downtown Dallas (75201, 75202), Uptown and Oak Lawn (75204, 75219), the Stemmons Corridor and Design District (75207, 75247), North Dallas and LBJ Freeway (75234, 75240, 75243, 75287), and industrial corridors throughout Dallas County.'
            },
            {
                'q': 'Does HWB provide commercial post-construction final cleaning in Dallas?',
                'a': 'Yes. Backed by an in-house Safety Department, HWB partners with commercial General Contractors across Dallas for three-phase construction cleanup—Phase 1 Rough Clean, Phase 2 Final Detail Clean, and Phase 3 Final Touch-Up prior to tenant occupancy.'
            },
            {
                'q': 'How quickly can HWB prepare a commercial cleaning quote in Dallas?',
                'a': 'Building details can be submitted at hwbcleaning.com/get-quote or by calling (214) 586-0257. HWB schedules an on-site walkthrough with facility management to build a custom scope of work, and a clear written quote will be provided.'
            }
        ]
    },
    'fort-worth': {
        'name': 'Fort Worth',
        'county': 'Tarrant County',
        'zip_codes': ['76102', '76104', '76107', '76116', '76155', '76177'],
        'corridors': ['Downtown Fort Worth & Sundance Square', 'AllianceTexas & I-35W Logistics Corridor', 'Near Southside Medical District', 'Centreport Business Park', 'Cultural District & West 7th'],
        'title': 'Commercial & Industrial Cleaning in Fort Worth | HWB Cleaning',
        'h1': 'Commercial & Industrial Cleaning Services in Fort Worth, TX',
        'meta_desc': 'Industrial warehouse floor scrubbing, nightly commercial janitorial, and 3-phase post-construction cleanup in Fort Worth and AllianceTexas, TX. Request a quote.',
        'desc': 'Built for Fort Worth commercial offices, Near Southside medical facilities, Centreport corporate hubs, and heavy-duty 3PL logistics centers along the AllianceTexas I-35W industrial corridor.',
        'faqs': [
            {
                'q': 'Does HWB provide industrial warehouse floor scrubbing in AllianceTexas and Fort Worth?',
                'a': 'Yes. Backed by an in-house Safety Department, HWB deploys heavy-duty auto-scrubbers and PPE and PIT-trained crews for concrete floor degreasing, dock bay sweeping, high-bay dusting, and 24/7 restroom sanitation across AllianceTexas (76177), Centreport (76155), and Fort Worth industrial parks.'
            },
            {
                'q': 'Can HWB service medical offices in the Fort Worth Near Southside Medical District?',
                'a': 'Yes. HWB crews use safe, proper-dilution disinfectants, HEPA filtration vacuums, and 4-color microfiber cloths for medical clinics, dental offices, and professional suites in 76104 and Downtown Fort Worth (76102).'
            },
            {
                'q': 'Does HWB offer post-construction cleanup for new commercial buildings in Tarrant County?',
                'a': 'Yes. HWB executes 3-phase Rough, Final, and Touch-Up construction cleaning for commercial, retail, industrial, and institutional projects across Fort Worth and Tarrant County.'
            }
        ]
    },
    'waxahachie': {
        'name': 'Waxahachie',
        'county': 'Ellis County',
        'zip_codes': ['75165', '75167'],
        'corridors': ['I-35E Industrial & Manufacturing Corridor', 'US-287 Commercial & Logistics Hub', 'Downtown Waxahachie & Civic Center', 'Northgate Business Park'],
        'title': 'Commercial & Industrial Cleaning in Waxahachie | HWB Cleaning',
        'h1': 'Commercial & Industrial Cleaning Services in Waxahachie, TX',
        'meta_desc': 'Reliable commercial janitorial, manufacturing plant sanitation, and post-construction cleanup in Waxahachie and Ellis County, TX. Request a custom quote today.',
        'desc': 'Delivering dependable nightly office janitorial, industrial plant restroom and breakroom sanitation, VCT floor waxing, and post-construction cleanup along the I-35E and US-287 corridors in Waxahachie and Ellis County.',
        'faqs': [
            {
                'q': 'What types of facilities does HWB clean in Waxahachie and Ellis County?',
                'a': 'HWB services manufacturing and distribution facilities along I-35E and US-287, medical and dental offices, private schools and daycares, banks, and municipal/commercial office buildings in Waxahachie (75165).'
            },
            {
                'q': 'Does HWB provide industrial floor scrubbing and VCT waxing in Waxahachie?',
                'a': 'Yes. HWB provides machine auto-scrubbing for warehouse concrete floors as well as VCT strip, seal, and wax services for commercial lobbies, breakrooms, and corridors in Ellis County.'
            },
            {
                'q': 'How is a site walkthrough scheduled in Waxahachie?',
                'a': 'Facility details can be submitted at hwbcleaning.com/get-quote or by calling (214) 586-0257 to schedule a complimentary on-site scope walkthrough.'
            }
        ]
    },
    'irving': {
        'name': 'Irving',
        'county': 'Dallas County',
        'zip_codes': ['75038', '75039', '75061', '75062', '75063'],
        'corridors': ['Las Colinas Urban Center', 'DFW Airport Freeport Logistics Corridor', 'SH-114 & John Carpenter Freeway', 'Royal Lane & Valley Ranch', 'SH-183 Commercial Corridor'],
        'title': 'Commercial Cleaning in Irving & Las Colinas, TX | HWB Cleaning',
        'h1': 'Commercial Cleaning & Janitorial Services in Irving & Las Colinas',
        'meta_desc': 'Reliable commercial cleaning, corporate janitorial, and post-construction cleanup in Irving and Las Colinas, TX. Request a custom walkthrough quote.',
        'desc': 'Delivering clinical-grade nightly janitorial, day porter staffing, and specialty floor care for corporate headquarters, medical plazas, and logistics hubs across Irving, Las Colinas, and DFW Airport corridors.',
        'faqs': [
            {
                'q': 'Does HWB service corporate offices in Las Colinas and Valley Ranch?',
                'a': 'Yes. HWB Cleaning Services LLC provides nightly janitorial, executive restroom detailing, day porter services, and carpet care for corporate offices across Las Colinas (75038, 75039) and Valley Ranch (75063).'
            },
            {
                'q': 'Does HWB clean airfreight and logistics warehouses near DFW Airport in Irving?',
                'a': 'Yes. HWB provides industrial concrete scrubbing, breakroom/locker room sanitization, and 24/7 shift janitorial for logistics and distribution centers along the Freeport Parkway and SH-114/SH-161 corridors.'
            },
            {
                'q': 'Can HWB provide Certificate of Insurance (COI) for Class-A property managers in Las Colinas?',
                'a': 'Yes. HWB issues property-specific Certificates of Insurance with Additional Insured and Waiver of Subrogation endorsements required by Class-A commercial property management firms.'
            }
        ]
    },
    'richardson': {
        'name': 'Richardson',
        'county': 'Dallas & Collin Counties',
        'zip_codes': ['75080', '75081', '75082'],
        'corridors': ['Telecom Corridor (US-75)', 'CityLine Mixed-Use Corporate District', 'Campbell Road & Arapaho Tech Parks', 'President George Bush Turnpike (SH-190)'],
        'title': 'Commercial Cleaning & Janitorial in Richardson | HWB Cleaning',
        'h1': 'Commercial Cleaning & Janitorial Services in Richardson',
        'meta_desc': 'Dependable commercial cleaning, office janitorial, and floor care in Richardson and the Telecom Corridor, TX. Request a custom walkthrough quote.',
        'desc': 'Supporting technology campuses, defense contractors, and Class-A office buildings across Richardson, the Telecom Corridor, and CityLine with vetted, badged cleaning technicians.',
        'faqs': [
            {
                'q': 'Does HWB serve technology campuses and offices in CityLine and the Richardson Telecom Corridor?',
                'a': 'Yes. HWB provides vetted, badged nightly janitorial and day porter crews for corporate buildings, engineering labs, and medical offices across CityLine (75082), Campbell Road (75080), and the US-75 Telecom Corridor (75081).'
            },
            {
                'q': 'What dust-control methods does HWB use for tech and electronics facilities in Richardson?',
                'a': 'HWB uses HEPA backpack vacuums, damp microfiber dust capture, and properly diluted neutral floor cleaners that never leave sticky buildup to protect sensitive server rooms, labs, and office equipment.'
            },
            {
                'q': 'Are flexible after-hours cleaning schedules available in Richardson?',
                'a': 'Yes. Cleaning schedules are customized for 1x to 7x per week, including evening, overnight, and weekend windows tailored to building security rules.'
            }
        ]
    },
    'allen': {
        'name': 'Allen',
        'county': 'Collin County',
        'zip_codes': ['75002', '75013'],
        'corridors': ['Watters Creek District', 'US-75 Central Expressway Corridor', 'Exchange Parkway & Stacy Road Plazas', 'SH-121 North Commercial Corridor'],
        'title': 'Commercial Cleaning & Janitorial in Allen, TX | HWB Cleaning',
        'h1': 'Commercial Cleaning & Janitorial Services in Allen, TX',
        'meta_desc': 'Reliable commercial office cleaning, educational facility sanitization, and floor care in Allen, TX along US-75 & Watters Creek. Request a quote today.',
        'desc': 'Providing dependable nightly office cleaning, daycare and school sanitization, medical clinic disinfection, and post-construction final cleans throughout Allen, Watters Creek, and the US-75 commercial corridor.',
        'faqs': [
            {
                'q': 'How close is HWB Cleaning Services LLC to commercial buildings in Allen, TX?',
                'a': 'HWB Cleaning Services LLC runs dedicated Collin County field supervisors along US-75 and SH-121, allowing rapid daily supervision, supply restocking, and fast response for commercial properties across Allen (75002, 75013).'
            },
            {
                'q': 'Does HWB clean child care centers, Montessori schools, and medical offices in Allen?',
                'a': 'Yes. HWB specializes in child-safe disinfection, 4-color microfiber cloth separation, and non-sticky floor care for Allen daycares, private schools, dental clinics, and professional office suites along Exchange Parkway, McDermott Drive, and Watters Creek.'
            },
            {
                'q': 'Can nightly janitorial be bundled with periodic carpet and floor waxing in Allen?',
                'a': 'Yes. HWB offers integrated maintenance programs combining nightly janitorial with quarterly VCT scrubbing/burnishing, carpet extraction, and interior/exterior glass cleaning.'
            }
        ]
    },
    'arlington': {
        'name': 'Arlington',
        'county': 'Tarrant County',
        'zip_codes': ['76001', '76006', '76010', '76011', '76014', '76017'],
        'corridors': ['Great Southwest Industrial District (SH-360)', 'I-30 Entertainment & Corporate District', 'I-20 Parks Commercial & Medical Corridor', 'Cooper Street & US-287 Corridor'],
        'title': 'Commercial & Industrial Cleaning in Arlington | HWB Cleaning',
        'h1': 'Commercial & Industrial Cleaning Services in Arlington, TX',
        'meta_desc': 'Heavy-duty industrial warehouse scrubbing, commercial janitorial, and post-construction cleanup in Arlington, TX. OSHA-trained crews. Request a quote.',
        'desc': 'Engineered for high-volume manufacturing plants, distribution centers in the Great Southwest Industrial District, medical offices, and commercial venues across Arlington and the Mid-Cities corridor.',
        'faqs': [
            {
                'q': 'Does HWB service warehouses in the Great Southwest Industrial District in Arlington?',
                'a': 'Yes. Backed by an in-house Safety Department, HWB provides ride-on and walk-behind auto-scrubber floor cleaning, high-volume employee restroom sanitization, breakroom cleaning, and trash handling across the SH-360 Great Southwest Industrial District (76010, 76011).'
            },
            {
                'q': 'Does HWB provide commercial office and medical cleaning in North and South Arlington?',
                'a': 'Yes. HWB services corporate offices near I-30 (76006, 76011) as well as medical plazas, clinics, and educational facilities along Cooper Street and I-20 (76014, 76017).'
            },
            {
                'q': 'Are HWB crews safety-trained for industrial and construction sites in Arlington?',
                'a': 'Yes. HWB maintains an in-house Safety Department, field supervisors hold OSHA 10/30 certifications, and crews are trained in full PPE and PIT (forklift/powered industrial truck) traffic safety with a verified 0.00 TRIR safety record.'
            }
        ]
    },
    'addison': {
        'name': 'Addison',
        'county': 'Dallas County',
        'zip_codes': ['75001'],
        'corridors': ['Quorum Drive & Dallas North Tollway', 'Belt Line Road Commercial Corridor', 'Addison Airport Business & Aviation Park', 'Midway Road Office Plazas'],
        'title': 'Commercial Office Cleaning in Addison, TX | HWB Cleaning',
        'h1': 'Commercial Office Cleaning & Janitorial Services in Addison, TX',
        'meta_desc': 'Executive office cleaning, commercial floor care, and day porter services in Addison and the Dallas North Tollway corridor, TX (75001). Request a free quote.',
        'desc': 'Maintaining pristine executive suites, financial institutions, aviation hangars, and multi-tenant commercial buildings throughout Addison, Quorum Drive, Belt Line Road, and the Dallas North Tollway corridor.',
        'faqs': [
            {
                'q': 'What types of businesses does HWB clean in Addison, TX (75001)?',
                'a': 'HWB cleans executive office suites, financial and legal firms along Quorum Drive and the Dallas North Tollway, corporate hangars and offices at Addison Airport, and commercial plazas along Belt Line Road and Midway Road.'
            },
            {
                'q': 'Can HWB provide high-detail executive suite and conference room cleaning in Addison?',
                'a': 'Yes. Addison crews specialize in streak-free interior glass partition cleaning, conference table and leather/wood care, breakroom appliance sanitization, and white-glove restroom maintenance.'
            },
            {
                'q': 'How are quality inspections handled for Addison office accounts?',
                'a': 'Field supervisors conduct regular digital quality audits scored against room-by-room scope checklists to ensure consistent morning readiness.'
            }
        ]
    },
    'prosper': {
        'name': 'Prosper',
        'county': 'Collin & Denton Counties',
        'zip_codes': ['75078'],
        'corridors': ['US-380 & Gates of Prosper Commercial District', 'Dallas North Tollway North Extension', 'Preston Road (SH-289) Medical & Retail Plazas', 'Windsong Ranch & PGA Parkway West Subdivision Corridors'],
        'title': 'Commercial & Construction Cleaning in Prosper, TX | HWB',
        'h1': 'Commercial & Subdivision Construction Cleaning in Prosper, TX',
        'meta_desc': 'Commercial office cleaning, daycare sanitization, 3-step neighborhood street cleanup, and post-construction final cleans in Prosper, TX. Request a quote.',
        'desc': 'Supporting Prosper commercial plazas, medical clinics, private academies, and active master-planned residential subdivisions along US-380, Preston Road, and the Dallas North Tollway with nightly janitorial, 3-Step Neighborhood & Street Cleanup, and 3-Phase interior final cleans.',
        'faqs': [
            {
                'q': 'Does HWB provide 3-Step Neighborhood Cleanup for homebuilders in Prosper, TX?',
                'a': 'Yes. Backed by an in-house Safety Department, HWB Cleaning Services LLC partners with residential builders and developers across Prosper (75078) to remove crew trash and lot debris during active construction, sweep mud and gravel from subdivision streets and gutters so transit lines pass City Inspection, and power wash streets and sidewalks.'
            },
            {
                'q': 'Does HWB clean medical offices, daycares, and retail centers along US-380 and Gates of Prosper?',
                'a': 'Yes. Background-checked crews provide nightly janitorial, 4-color microfiber cloth separation, and non-sticky floor care for clinics, early childhood academies, and commercial offices along US-380 and Preston Road.'
            },
            {
                'q': 'Can HWB handle 3-phase interior final cleans for new homes and commercial buildings in Prosper?',
                'a': 'Yes. PPE and PIT-trained crews execute Phase 1 Rough Clean, Phase 2 Final Detail Clean, and Phase 3 Final Touch-Up for commercial finish-outs and newly built properties in Prosper.'
            }
        ]
    },
    'celina': {
        'name': 'Celina',
        'county': 'Collin & Denton Counties',
        'zip_codes': ['75009'],
        'corridors': ['Preston Road (SH-289) Commercial & Civic Corridor', 'Dallas North Tollway Extension Corridor', 'Outer Loop & FM-428 Growth District', 'Light Farms & Mustang Lakes Subdivision Corridors'],
        'title': 'Commercial & Subdivision Cleaning in Celina, TX | HWB',
        'h1': 'Commercial & Subdivision Construction Cleaning in Celina, TX',
        'meta_desc': '3-step neighborhood street cleanup for homebuilders, commercial janitorial, and daycare sanitization in Celina, TX (Preston Rd & DNT). Request a quote.',
        'desc': 'Built for one of North Texas fastest-growing communities—delivering 3-Step Neighborhood & Street Cleanup for active residential subdivisions, 3-Phase new home and commercial final cleans, and dependable nightly janitorial for Celina schools, daycares, and offices.',
        'faqs': [
            {
                'q': 'How does HWB help residential builders keep active subdivisions clean in Celina, TX?',
                'a': 'Backed by HWB’s in-house Safety Department, 3-Step Neighborhood Cleanup crews patrol active Celina communities (75009) during construction to clear trade debris and blown trash, sweep mud and gravel from streets and curbs so transit lines stay ready for City Inspectors, and power wash model-home corridors.'
            },
            {
                'q': 'Does HWB provide commercial cleaning for offices, schools, and daycares in Celina?',
                'a': 'Yes. Located nearby in Collin County, supervised night crews provide daily janitorial, restroom sanitization, and floor care for Celina medical clinics, daycares, churches, and commercial suites along Preston Road.'
            },
            {
                'q': 'How quickly can HWB start a construction or commercial cleaning scope in Celina?',
                'a': 'Project details can be submitted at hwbcleaning.com/get-quote or by calling (214) 586-0257. HWB performs an on-site walkthrough to build a custom scope of work, and a clear written quote will be provided.'
            }
        ]
    },
    'denton': {
        'name': 'Denton',
        'county': 'Denton County',
        'zip_codes': ['76201', '76205', '76207', '76208', '76209', '76210'],
        'corridors': ['I-35E & I-35W Industrial & Logistics Merge', 'Rayzor Ranch & US-380 Commercial Corridor', 'Denton Enterprise Airport & Westpark Industrial District', 'Downtown Denton & Medical Center District'],
        'title': 'Commercial & Industrial Cleaning in Denton, TX | HWB',
        'h1': 'Commercial, Industrial & Construction Cleaning in Denton, TX',
        'meta_desc': 'Commercial office janitorial, warehouse floor scrubbing, 3-step neighborhood cleanup, and post-construction final cleans in Denton, TX. Request a quote.',
        'desc': 'Serving manufacturing and distribution centers along I-35E/I-35W and Denton Enterprise Airport, medical offices, schools, and fast-growing residential developments across Denton County with insured, OSHA-trained crews.',
        'faqs': [
            {
                'q': 'Does HWB provide industrial warehouse floor scrubbing in Denton, TX?',
                'a': 'Yes. HWB deploys heavy-duty auto-scrubbers for concrete warehouse floors, shipping docks, and plant restrooms across the Denton Enterprise Airport industrial park and I-35E/I-35W logistics corridors (76205, 76207).'
            },
            {
                'q': 'Does HWB offer 3-Step Neighborhood Cleanup and 3-Phase Final Cleaning in Denton County?',
                'a': 'Yes. Backed by an in-house Safety Department, HWB supports residential subdivision builders and commercial general contractors throughout Denton (76201, 76208, 76210) with active lot/street debris cleanup for City Inspections and 3-Phase interior rough, final, and touch-up cleaning.'
            },
            {
                'q': 'Can HWB service medical clinics and educational facilities in Denton?',
                'a': 'Yes. Vetted technicians use safe, proper-dilution disinfectants, HEPA vacuums, and 4-color microfiber cloths for Denton medical plazas, dental offices, and private schools.'
            }
        ]
    },
    'rockwall': {
        'name': 'Rockwall',
        'county': 'Rockwall County',
        'zip_codes': ['75032', '75087'],
        'corridors': ['I-30 Commercial & Harbor District', 'Rockwall Technology Park', 'SH-205 (Goliad St) & Ridge Road Medical Plazas', 'Horizon Road & Lake Ray Hubbard Residential Corridors'],
        'title': 'Commercial & Construction Cleaning in Rockwall, TX | HWB',
        'h1': 'Commercial & Construction Cleaning Services in Rockwall, TX',
        'meta_desc': 'Commercial janitorial, medical office disinfection, 3-step neighborhood street cleanup, and final cleans in Rockwall, TX (I-30 & SH-205). Get a quote.',
        'desc': 'Delivering nightly office janitorial, clinical restroom sanitization, industrial technology park maintenance, and 3-Step Neighborhood & Post-Construction Cleanup throughout Rockwall and the I-30 East corridor.',
        'faqs': [
            {
                'q': 'Which commercial areas in Rockwall does HWB Cleaning Services LLC cover?',
                'a': 'HWB covers the I-30 commercial corridor, Rockwall Technology Park, Ridge Road and Horizon Road medical and professional plazas, and new residential developments across 75087 and 75032.'
            },
            {
                'q': 'Does HWB provide post-construction final cleaning and subdivision cleanup in Rockwall County?',
                'a': 'Yes. Backed by an in-house Safety Department, HWB provides both 3-Step Neighborhood & Street Cleanup to keep transit lines free of debris for City Inspectors and 3-Phase interior final cleans for new commercial and medical build-outs in Rockwall.'
            },
            {
                'q': 'Are Rockwall cleaning crews insured and background-checked?',
                'a': 'Yes. Every technician is background-checked and covered by full Commercial General Liability and Workers Compensation insurance.'
            }
        ]
    },
    'southlake': {
        'name': 'Southlake',
        'county': 'Tarrant & Denton Counties',
        'zip_codes': ['76092'],
        'corridors': ['Southlake Town Square & State Hwy 114 Corridor', 'FM-1709 (Southlake Blvd) Executive & Medical Plazas', 'Kimball Avenue & Carroll Avenue Professional Suites', 'Gateway Plaza & Solana Corporate Corridor'],
        'title': 'Commercial & Executive Cleaning in Southlake, TX | HWB',
        'h1': 'Commercial & Executive Office Cleaning in Southlake, TX',
        'meta_desc': 'Executive office janitorial, medical clinic cleaning, floor care, and post-construction cleanup in Southlake, TX (Town Square & SH-114). Request a quote.',
        'desc': 'Providing white-glove nightly janitorial, day porter staffing, natural stone and carpet care, medical clinic disinfection, and post-construction final detailing for premier offices and retail destinations across Southlake (76092).',
        'faqs': [
            {
                'q': 'Does HWB clean executive offices and medical suites along SH-114 and Southlake Blvd?',
                'a': 'Yes. HWB provides detail-focused nightly janitorial, day porter coverage, streak-free glass partition cleaning, and clinical sanitization for corporate offices, wealth management suites, and medical clinics across Southlake (76092).'
            },
            {
                'q': 'Can HWB handle luxury retail and commercial post-construction final cleans in Southlake?',
                'a': 'Yes. Safety-trained final clean specialists perform 3-phase rough, detail, and touch-up cleaning for high-end retail finish-outs, medical clinics, and commercial build-outs in Southlake.'
            },
            {
                'q': 'What specialty floor maintenance is available for Southlake commercial buildings?',
                'a': 'HWB offers marble, travertine, and terrazzo polishing, commercial hot-water carpet extraction, ceramic tile and grout restoration, and VCT strip and wax programs.'
            }
        ]
    },
    'grand-prairie': {
        'name': 'Grand Prairie',
        'county': 'Dallas & Tarrant Counties',
        'zip_codes': ['75050', '75051', '75052', '75054'],
        'corridors': ['Great Southwest Industrial District (I-30 & SH-360)', 'President George Bush Turnpike (SH-161) Logistics Corridor', 'I-20 Commercial & Retail Corridor', 'Wildlife Parkway & Forum Drive Distribution Hubs'],
        'title': 'Industrial & Commercial Cleaning in Grand Prairie | HWB',
        'h1': 'Industrial & Commercial Cleaning Services in Grand Prairie, TX',
        'meta_desc': 'Warehouse floor scrubbing, commercial office janitorial, and post-construction cleanup in Grand Prairie, TX (Great Southwest & SH-161). Request a quote.',
        'desc': 'Engineered for high-volume 3PL distribution centers, manufacturing plants in the Great Southwest Industrial District, corporate offices along SH-161, and new construction projects throughout Grand Prairie.',
        'faqs': [
            {
                'q': 'Does HWB provide warehouse floor scrubbing in the Grand Prairie Great Southwest Industrial District?',
                'a': 'Yes. HWB deploys ride-on and walk-behind auto-scrubbers for concrete warehouse floors, dock bays, and high-traffic plant restrooms and breakrooms across 75050, 75051, and 75052.'
            },
            {
                'q': 'Does HWB offer 3-phase post-construction cleanup for new warehouses and offices in Grand Prairie?',
                'a': 'Yes. Backed by an in-house Safety Department, HWB partners with general contractors along SH-161, I-30, and I-20 for 3-Phase Rough Clean, Final Detail Clean, and Final Touch-Up.'
            },
            {
                'q': 'Can HWB staff both day porters and night janitorial crews for Grand Prairie facilities?',
                'a': 'Yes. HWB provides flexible 1x to 7x weekly schedules including daytime shift porters and overnight cleaning crews tailored to 24/7 manufacturing and distribution operations.'
            }
        ]
    },
    'mansfield': {
        'name': 'Mansfield',
        'county': 'Tarrant, Johnson & Ellis Counties',
        'zip_codes': ['76063'],
        'corridors': ['US-287 & SH-360 Commercial & Medical Corridor', 'Broad Street & Matlock Road Professional Plazas', 'Mansfield Industrial Park & Heritage Parkway', 'South Mansfield Master-Planned Subdivision Corridors'],
        'title': 'Commercial & Construction Cleaning in Mansfield, TX | HWB',
        'h1': 'Commercial & Construction Cleaning Services in Mansfield, TX',
        'meta_desc': 'Commercial office janitorial, daycare sanitization, 3-step neighborhood cleanup, and final cleans in Mansfield, TX (US-287 and SH-360). Get a quote.',
        'desc': 'Serving Mansfield medical plazas, private schools and daycares, industrial parks, and booming residential subdivisions along US-287 and SH-360 with nightly janitorial, 3-Step Neighborhood Cleanup, and 3-Phase post-construction final cleans.',
        'faqs': [
            {
                'q': 'Does HWB provide 3-Step Neighborhood & Street Cleanup for builders in Mansfield, TX?',
                'a': 'Yes. Backed by an in-house Safety Department, HWB supports residential builders across Mansfield (76063) with ongoing builder trash and debris removal during construction, street and gutter sweeping so transit lines pass City Inspection, and final community washdowns.'
            },
            {
                'q': 'Does HWB clean medical offices, daycares, and commercial buildings along US-287 and SH-360?',
                'a': 'Yes. Background-checked crews provide nightly janitorial, 4-color microfiber cloth separation, and non-sticky floor care for Mansfield clinics, pediatric centers, schools, and corporate offices.'
            },
            {
                'q': 'Can HWB perform 3-phase interior final cleans for new commercial buildings in Mansfield?',
                'a': 'Yes. PPE and PIT-trained crews execute Phase 1 Rough Clean, Phase 2 Final Detail Clean, and Phase 3 Final Touch-Up so newly built properties pass superintendent and city inspections on the first walkthrough.'
            }
        ]
    }
}

# Verified Commercial Client References (Empirical Signed Letters on File — BUG-204)
# Active recurring client names are intentionally excluded to prevent competitor targeting.
VERIFIED_DFW_REFERENCES = {
    'urban_bluff_dallas': {
        'client': 'Urban Bluff Industrial',
        'location': 'Dallas, TX (North Dallas Corridor)',
        'tenure': 'Commercial & Industrial Reference',
        'scope': 'General Janitorial, Restoration & Specialty Floor Care',
        'quote': 'Their team was professional, responsive, punctual, and attentive to our facility’s schedule, safety and cleanliness standards. They performed satisfactorily on all work completed for our facilities.',
        'attribution': 'Partner — Urban Bluff Industrial (Signed Reference Letter on File)',
    },
    'ntx_dealz_arlington': {
        'client': 'NTX Dealz',
        'location': 'Arlington, TX (Mid-Cities / Tarrant County)',
        'tenure': '7+ Years Commercial Relationship',
        'scope': 'Warehouse Cleaning, Property Cleanouts & Floor Maintenance',
        'quote': 'HWB Cleaning Company has been a valuable resource over the years, providing dependable support for commercial cleaning, warehouse work, and floor maintenance.',
        'attribution': 'Managing Director & Owner — NTX Dealz (Signed Reference Letter on File)',
    },
}

# Substantive City-Specific Local Operations, Proactive Site Planning & Regional Mesh (BUG-204)
CITY_LOCAL_OPERATIONS = {
    'dallas': {
        'local_overview': 'Dallas commercial buildings span multi-tenant Downtown and Uptown towers, Design District showrooms, Southwestern Medical District clinics, and high-bay Stemmons Corridor distribution hubs. HWB Cleaning Services LLC has maintained active commercial facilities in Dallas since January 2018, coordinating badged after-hours access, loading-dock staging, and room-by-room floor care across Dallas County.',
        'local_challenges': [
            'Downtown & Uptown Security & Freight Coordination: Badged technicians follow strict building keycard logs, freight-elevator sign-ins, and quiet after-hours lock-up rules across multi-tenant towers.',
            'Design District & Showroom Floor Finish Protection: Showroom tile, stone, and polished concrete receive exact neutral-cleaner dilution so floors dry streak-free without dulling residue before morning clients arrive.',
            'Stemmons & I-635 Dust and Dock Traffic Control: Industrial auto-scrubbers and HEPA vacuums remove heavy truck-bay grit and tracked-in dust from warehouse offices and restrooms.',
        ],
        'nearby_cities': ['richardson', 'addison', 'irving', 'plano', 'grand-prairie'],
        'primary_ref_key': 'urban_bluff_dallas',
        'secondary_ref_key': 'ntx_dealz_arlington',
    },
    'plano': {
        'local_overview': 'Plano pairs high-density corporate headquarters in Legacy West and Granite Park with medical plazas along Preston Road, private academies, and light-industrial R&D buildings along US-75 and Plano Parkway. HWB structures Plano cleaning schedules around executive conference traffic, daytime lobby upkeep, and documented after-hours checklists.',
        'local_challenges': [
            'Legacy West & Granite Park Multi-Shift Coverage: Uniformed day porters keep high-traffic lobbies, coffee stations, and restrooms refreshed between meetings while night teams handle full sanitization.',
            'Preston Road & Coit Medical/Childcare Separation: Strictly separated 4-color microfiber cloths prevent cross-contact between restroom fixtures, breakrooms, exam rooms, and classrooms.',
            'East Plano Flex & VCT Floor Maintenance: Scheduled machine scrubbing, burnishing, and multi-coat VCT refinishing keep high-traffic hallways bright without disrupting weekday office shifts.',
        ],
        'nearby_cities': ['frisco', 'richardson', 'allen', 'addison', 'dallas'],
        'primary_ref_key': 'urban_bluff_dallas',
        'secondary_ref_key': 'ntx_dealz_arlington',
    },
    'frisco': {
        'local_overview': 'Frisco is one of North Texas’s most active corridors for Class-A office suites, pediatric and medical plazas, private schools, and commercial finish-outs around Hall Park, The Star, Frisco Station, and PGA Parkway. HWB plans Frisco accounts to handle fine construction dust from nearby growth while protecting new glass, flooring, and finishes.',
        'local_challenges': [
            'Fine Exterior Construction Dust Control: Active development along the Dallas North Tollway and PGA Parkway tracks fine silt into lobbies; HEPA vacuuming and clean flat-mops protect new LVT and tile.',
            'Medical, Dental & Private Academy Readiness: Background-checked evening crews reset waiting areas, classrooms, and restrooms before 6:30 AM arrivals with zero sticky floor residue.',
            '3-Phase Finish-Out Handovers for General Contractors: PPE-trained final-clean teams remove paint specks, adhesive, and drywall dust so Frisco build-outs pass superintendent walkthroughs cleanly.',
        ],
        'nearby_cities': ['plano', 'mckinney', 'prosper', 'allen', 'denton'],
        'primary_ref_key': 'urban_bluff_dallas',
        'secondary_ref_key': 'ntx_dealz_arlington',
    },
    'mckinney': {
        'local_overview': 'McKinney combines corporate campuses in Craig Ranch, clinics and childcare centers along SH-121 and Eldorado Parkway, historic downtown commercial spaces, and expanding industrial parks near McKinney National Airport. Local Collin County supervisors walk McKinney sites directly so every room checklist matches the building’s real daily traffic.',
        'local_challenges': [
            'Craig Ranch & SH-121 Office Consistency: Dedicated local supervisors audit restrooms, breakrooms, and conference glass regularly so recurring night crews stay consistent month after month.',
            'Childcare & School Morning-Drop-Off Standards: Proper neutral-cleaner measurement keeps classroom and toddler restroom floors smooth, dry, and safe without chemical buildup.',
            'Airport Corridor Industrial & New Build Support: Scheduled concrete scrubbing and 3-phase post-construction final cleans keep McKinney warehouses and new commercial spaces inspection-ready.',
        ],
        'nearby_cities': ['allen', 'frisco', 'prosper', 'celina', 'plano'],
        'primary_ref_key': 'urban_bluff_dallas',
        'secondary_ref_key': 'ntx_dealz_arlington',
    },
    'fort-worth': {
        'local_overview': 'Fort Worth’s commercial footprint spans heavy 3PL distribution centers along the AllianceTexas I-35W corridor, Centreport corporate offices, Near Southside medical clinics, and Downtown Sundance Square buildings. HWB pairs heavy industrial floor equipment with clinical office crews across Tarrant County.',
        'local_challenges': [
            'AllianceTexas & I-35W Forklift-Safe Floor Scrubbing: Ride-on and walk-behind scrubbers clear pallet scraps, tire marks, and oil residue around live shift handovers without slowing dock flow.',
            'Near Southside Medical & Office Sanitation: Color-coded microfiber separation and HEPA filtration protect patient waiting rooms, exam areas, and multi-tenant professional suites.',
            'Tarrant County New Construction Handover: Safety-trained crews execute Rough, Final, and Touch-Up phases for industrial tilt-walls, medical suites, and retail builds.',
        ],
        'nearby_cities': ['arlington', 'grand-prairie', 'southlake', 'mansfield', 'denton'],
        'primary_ref_key': 'ntx_dealz_arlington',
        'secondary_ref_key': 'urban_bluff_dallas',
    },
    'arlington': {
        'local_overview': 'Arlington anchors the Mid-Cities industrial and commercial core along the SH-360 Great Southwest Industrial District, I-30 corporate corridors, and I-20 medical and retail plazas. HWB brings more than seven years of proven commercial, warehouse, and floor-maintenance service in Arlington backed by signed client references.',
        'local_challenges': [
            'Great Southwest Industrial Shift Restrooms & Floors: High-volume breakrooms, locker rooms, and concrete aisles receive scheduled degreasing and sanitization timed around plant shifts.',
            'Multi-Tenant Office & Clinic Upkeep Along I-30 and I-20: Evening janitorial crews reset reception glass, exam corridors, and restrooms with documented lock-up verification.',
            'Turnkey Property Cleanouts & Floor Restoration: Rapid-mobilization teams handle warehouse cleanouts, VCT strip-and-wax renewals, and post-construction turnarounds across Arlington.',
        ],
        'nearby_cities': ['grand-prairie', 'fort-worth', 'mansfield', 'irving', 'southlake'],
        'primary_ref_key': 'ntx_dealz_arlington',
        'secondary_ref_key': 'urban_bluff_dallas',
    },
    'irving': {
        'local_overview': 'Irving blends Class-A corporate towers in Las Colinas with airfreight and logistics warehouses along Freeport Parkway near DFW Airport and Valley Ranch medical plazas. HWB supports Irving property managers with COI-ready compliance documentation, day porters, and after-hours crews.',
        'local_challenges': [
            'Las Colinas Class-A Property Management Standards: Property-specific Certificates of Insurance, uniformed staff, and strict lobby glass and stone care protect tenant satisfaction.',
            'Freeport & DFW Airport 24/7 Logistics Traffic: Crews coordinate around round-the-clock airfreight shifts to keep dock offices, restrooms, and concrete lanes clear of debris.',
            'Valley Ranch & SH-114 Executive Office Security: Background-checked teams follow suite alarm steps and leave employee workstations undisturbed.',
        ],
        'nearby_cities': ['dallas', 'addison', 'grand-prairie', 'arlington', 'southlake'],
        'primary_ref_key': 'urban_bluff_dallas',
        'secondary_ref_key': 'ntx_dealz_arlington',
    },
    'richardson': {
        'local_overview': 'Richardson’s Telecom Corridor along US-75, CityLine corporate campuses, and Campbell Road engineering parks require quiet, detail-focused janitorial crews comfortable with badge-controlled buildings and sensitive technical spaces. HWB builds room-by-room scopes that protect electronics, labs, and executive common areas.',
        'local_challenges': [
            'Low-Dust Care Around Tech & Engineering Spaces: Damp microfiber dusting and HEPA backpack vacuums capture fine particulates without dispersing dust near server racks or lab benches.',
            'CityLine High-Traffic Lobby & Restroom Resets: Coordinated daytime porter visits and nightly deep sanitization keep multi-floor tenant spaces ready for clients and staff.',
            'Strict Badge & Alarm Verification: Every Richardson crew follows written door-lock, alarm-arming, and after-hours sign-out checklists.',
        ],
        'nearby_cities': ['plano', 'dallas', 'addison', 'allen', 'rockwall'],
        'primary_ref_key': 'urban_bluff_dallas',
        'secondary_ref_key': 'ntx_dealz_arlington',
    },
    'allen': {
        'local_overview': 'Allen’s commercial mix centers on Watters Creek offices, US-75 corporate suites, Exchange Parkway medical clinics, and family-focused daycares and private schools. Local Collin County supervisors keep Allen accounts closely monitored with quick supply restocking and responsive walkthrough support.',
        'local_challenges': [
            'Childcare & Private School Safe Floor Chemistry: Exact neutral dilution leaves classroom vinyl and tile smooth and dry—never sticky—for early morning drop-off.',
            'Watters Creek & US-75 Client-Facing Appearance: Entry glass, reception counters, and shared restrooms are detailed nightly to maintain a crisp first impression.',
            'Bundled Quarterly Floor & Carpet Care: Combining nightly janitorial with scheduled VCT burnishing and carpet extraction extends flooring life across high-traffic hallways.',
        ],
        'nearby_cities': ['mckinney', 'plano', 'frisco', 'richardson', 'prosper'],
        'primary_ref_key': 'urban_bluff_dallas',
        'secondary_ref_key': 'ntx_dealz_arlington',
    },
    'addison': {
        'local_overview': 'Addison packs executive headquarters, financial and legal suites, corporate aviation hangars near Addison Airport, and busy Belt Line Road commercial plazas into a compact, high-expectation business hub. HWB delivers detail-first office cleaning and glass care tailored to client-facing suites.',
        'local_challenges': [
            'Conference Glass & Executive Finish Care: Streak-free glass partitions, spotless boardrooms, and dust-free millwork keep client presentations sharp.',
            'Addison Airport Hangar & Office Maintenance: Specialized floor scrubbing for hangar transitions paired with executive suite janitorial under one accountable supervisor.',
            'High-Frequency Multi-Tenant Restrooms: Thorough restroom sanitization and consumable restocking prevent mid-week shortages in busy Quorum Drive buildings.',
        ],
        'nearby_cities': ['dallas', 'plano', 'richardson', 'irving', 'frisco'],
        'primary_ref_key': 'urban_bluff_dallas',
        'secondary_ref_key': 'ntx_dealz_arlington',
    },
    'prosper': {
        'local_overview': 'Prosper’s rapid expansion along US-380, Preston Road, and the Dallas North Tollway brings together new medical offices, private academies, retail centers, and active master-planned residential subdivisions. HWB serves both completed Prosper facilities and active builder communities.',
        'local_challenges': [
            'Active Subdivision Transit-Line Sweeping: 3-Step Neighborhood Cleanup crews clear builder trash, lumber scraps, and mud from streets and gutters so developments pass City Inspection.',
            'New Medical & Childcare Opening Readiness: 3-Phase interior final cleans transition smoothly into ongoing nightly janitorial once tenants open their doors.',
            'Dust-Heavy Growth Corridor Maintenance: Extra entry-mat extraction and hard-floor neutral mopping counter clay soil and dust tracked in from nearby US-380 construction.',
        ],
        'nearby_cities': ['celina', 'frisco', 'mckinney', 'denton', 'allen'],
        'primary_ref_key': 'urban_bluff_dallas',
        'secondary_ref_key': 'ntx_dealz_arlington',
    },
    'celina': {
        'local_overview': 'Celina is among the fastest-growing residential and commercial corridors in North Texas along Preston Road, FM-428, and the Dallas North Tollway extension. HWB supports homebuilders with active subdivision cleanup while providing dependable nightly cleaning for Celina’s schools, churches, clinics, and offices.',
        'local_challenges': [
            'Builder Lot & Street Compliance for City Inspectors: Scheduled patrols clear blown packaging, concrete washout grit, and mud from active subdivision streets and sidewalks.',
            '3-Phase New-Build Final Detailing: Trained crews handle rough debris removal, window and fixture detailing, and final walkthrough touch-ups before handover.',
            'Reliable Collin County Nightly Supervision: Celina offices, daycares, and clinics receive the same supervised quality checks and lock-up standards as core DFW metros.',
        ],
        'nearby_cities': ['prosper', 'mckinney', 'frisco', 'denton', 'allen'],
        'primary_ref_key': 'urban_bluff_dallas',
        'secondary_ref_key': 'ntx_dealz_arlington',
    },
    'denton': {
        'local_overview': 'Denton combines major logistics and manufacturing facilities around Denton Enterprise Airport and the I-35E/I-35W merge with Rayzor Ranch commercial suites, medical centers, and expanding residential developments. HWB supports both industrial floor programs and daily commercial janitorial across Denton County.',
        'local_challenges': [
            'Airport & I-35 Industrial Concrete Scrubbing: Heavy-duty scrubber-sweepers clear forklift marks, warehouse dust, and dock debris while respecting active plant traffic lanes.',
            'Medical & Educational Facility Cross-Contamination Control: 4-color microfiber separation and HEPA vacuums keep Denton clinics and schools clean without harsh residue.',
            'Subdivision & Commercial Construction Turnarounds: Combined exterior street cleanup and 3-phase interior final cleans help Denton builders stay on schedule.',
        ],
        'nearby_cities': ['frisco', 'prosper', 'celina', 'southlake', 'fort-worth'],
        'primary_ref_key': 'urban_bluff_dallas',
        'secondary_ref_key': 'ntx_dealz_arlington',
    },
    'rockwall': {
        'local_overview': 'Rockwall serves the growing I-30 East commercial corridor, including Rockwall Technology Park, Ridge Road and SH-205 medical plazas, local schools, and lakeside residential developments. HWB provides insured nightly janitorial, floor care, and construction cleanup across Rockwall County.',
        'local_challenges': [
            'Technology Park & Industrial Office Upkeep: Coordinated warehouse floor care and office restroom/breakroom sanitization under one written scope.',
            'Medical & Dental Suite Precision Along SH-205: Vetted evening teams follow strict exam-room checklists, clean waiting glass, and verified suite lock-up.',
            'New Build & Subdivision Cleanup Readiness: Safety-trained crews keep active construction lanes clear and deliver turnkey 3-phase final cleans.',
        ],
        'nearby_cities': ['dallas', 'richardson', 'plano', 'allen', 'mckinney'],
        'primary_ref_key': 'urban_bluff_dallas',
        'secondary_ref_key': 'ntx_dealz_arlington',
    },
    'southlake': {
        'local_overview': 'Southlake’s Town Square, SH-114 corporate corridors, and Southlake Boulevard medical and wealth-management suites demand high-finish detailing and discreet, background-checked personnel. HWB delivers executive janitorial, natural stone care, and luxury retail final cleans in 76092.',
        'local_challenges': [
            'Natural Stone, Marble & High-Gloss Tile Care: Neutral pH solutions and scheduled polishing protect expensive lobby stone and showroom tile from etching or hazy film.',
            'Discreet Executive & Medical Suite Standards: Uniformed, vetted technicians protect confidential desk areas while keeping glass, kitchens, and restrooms spotless.',
            'Retail & Medical Finish-Out Final Detailing: Careful fixture, millwork, and glass cleaning prepares new Southlake spaces for opening day without scratches.',
        ],
        'nearby_cities': ['irving', 'fort-worth', 'arlington', 'denton', 'grand-prairie'],
        'primary_ref_key': 'ntx_dealz_arlington',
        'secondary_ref_key': 'urban_bluff_dallas',
    },
    'grand-prairie': {
        'local_overview': 'Grand Prairie sits at the center of the Great Southwest Industrial District and the SH-161 logistics corridor, supporting massive 3PL distribution centers, light manufacturing plants, and I-20 commercial offices. HWB delivers heavy-duty industrial scrubbing, shift janitorial, and construction final cleans across 75050–75054.',
        'local_challenges': [
            'High-Bay 3PL Concrete Floor Maintenance: Ride-on auto-scrubbers remove tire marks, pallet dust, and hydraulic spots to protect forklift tires and keep inspection aisles bright.',
            '24/7 Shift Breakroom & Restroom Sanitation: Flexible multi-shift schedules keep employee locker rooms, restrooms, and lunch areas clean between shift changes.',
            'Tilt-Wall Warehouse Final Cleans: Safety-trained crews clear construction dust from offices, glass, and floor slabs prior to tenant rack installation.',
        ],
        'nearby_cities': ['arlington', 'irving', 'dallas', 'fort-worth', 'mansfield'],
        'primary_ref_key': 'ntx_dealz_arlington',
        'secondary_ref_key': 'urban_bluff_dallas',
    },
    'mansfield': {
        'local_overview': 'Mansfield’s fast-growing US-287 and SH-360 corridors combine medical plazas, private schools and daycares, Heritage Parkway industrial parks, and expanding master-planned neighborhoods. HWB supports Mansfield commercial buildings and homebuilders with reliable supervised crews.',
        'local_challenges': [
            'Medical, School & Daycare Daily Sanitization: 4-color microfiber separation and non-sticky floor care keep clinics and classrooms spotless before morning opening.',
            'South Mansfield Builder Street & Lot Sweeping: 3-Step Neighborhood Cleanup keeps curbs, gutters, and transit lines clear of debris for City Inspectors.',
            'Industrial Park & Commercial Build-Out Support: Auto-scrubber concrete cleaning and 3-phase interior final cleans keep Mansfield properties inspection-ready.',
        ],
        'nearby_cities': ['arlington', 'grand-prairie', 'fort-worth', 'waxahachie', 'dallas'],
        'primary_ref_key': 'ntx_dealz_arlington',
        'secondary_ref_key': 'urban_bluff_dallas',
    },
    'waxahachie': {
        'local_overview': 'Waxahachie anchors Ellis County’s growing I-35E and US-287 manufacturing, distribution, municipal, and medical corridors. HWB delivers dependable scheduled janitorial, industrial floor scrubbing, VCT floor waxing, and post-construction cleanup throughout Waxahachie.',
        'local_challenges': [
            'I-35E & US-287 Plant Restroom & Floor Care: Machine concrete scrubbing and high-traffic breakroom sanitization tailored to manufacturing and distribution schedules.',
            'Commercial Office & Clinic Consistency: Background-checked crews follow custom room-by-room checklists for banks, clinics, schools, and local offices.',
            'VCT Floor Refinishing & New-Build Final Cleans: Scheduled strip-and-wax maintenance and 3-phase construction cleans extend surface life and ensure clean handovers.',
        ],
        'nearby_cities': ['mansfield', 'arlington', 'grand-prairie', 'dallas', 'fort-worth'],
        'primary_ref_key': 'ntx_dealz_arlington',
        'secondary_ref_key': 'urban_bluff_dallas',
    },
}

FACILITIES_DATA = {
    'daycare-childcare': {
        'slug': 'daycare-childcare',
        'name': 'Daycares & Early Learning Centers',
        'short_name': 'Daycares & Preschools',
        'crm_facility_type': 'Child Care Center',
        'crm_industry': 'Child Care',
        'db_leads_count': 8463,
        'icon': 'fa-children',
        'badge': 'Safe, Reliable Daycare & Preschool Cleaning',
        'regulatory_standard': 'Custom Room-by-Room Checklists • Proper Chemical Dilution (No Sticky Floors) • Strict Nightly Lock-Up Security',
        'hero_image': '/static/img/hero_facility_daycare.webp',
        'title': 'Daycare & Child Care Cleaning in DFW, TX | HWB Cleaning',
        'h1': 'Daycare, Preschool & Early Learning Center Cleaning in DFW',
        'meta_desc': 'Custom nightly cleaning for DFW daycares and preschools—properly diluted child-safe cleaners, residue-free floors (never sticky), and strict security.',
        'desc': 'Parents notice the cleanliness of a childcare center the moment morning drop-off begins. HWB Cleaning builds a custom room-by-room cleaning plan covering classrooms, infant rooms, and toddler restrooms—using properly measured child-safe cleaners, leaving floors clean and never sticky, and locking up the building securely every single night.',
        'highlights': [
            'Cleaning From the Parent & Director Perspective (Fingerprint-free entry glass, fresh-smelling toddler restrooms, clean cubbies & spotless infant floors at 6:30 AM)',
            'No Sticky Floors — Proper Chemical Dilution & Clean Microfiber Pads So Classroom Floors Feel Smooth, Dry & Residue-Free',
            'Correct Chemical Usage & 4-Color Microfiber System (Red for toilets, Yellow for sinks, Green for food areas, Blue for classrooms & toys)',
            'Strict Facility Security & Lock-Up Rules (Background-checked crews who never prop doors open, check every door/window & arm the building alarm)',
            'Custom Scope of Work Built Around Each Center (Tailored to infant rooms, nap areas, playground restrooms & weekly schedules)'
        ],
        'faqs': [
            {
                'q': 'Why do some cleaning crews leave daycare floors feeling sticky, and how does HWB prevent it?',
                'a': 'Sticky floors happen when cleaners pour too much soap into a bucket or reuse dirty mop water, leaving a chemical film that traps dirt where infants crawl. HWB measures the exact dilution of neutral floor cleaner and uses fresh microfiber flat-mop pads for each classroom so floors stay clean, smooth, and completely residue-free.'
            },
            {
                'q': 'How does HWB keep a daycare building secure and ensure the right chemicals are used?',
                'a': 'Every technician is background-checked and trained on proper chemical usage and the 4-Color Microfiber System (Red for toilets, Yellow for sinks, Green for kitchens, Blue for classrooms). At the end of each shift, the crew checks all exterior doors, never props doors open, and arms the building security alarm.'
            },
            {
                'q': 'Can the cleaning checklist be customized for infant rooms, toddler restrooms, and center budgets?',
                'a': 'Yes. HWB walks the daycare with the center director to review what matters most to staff and parents—from entry door glass and diaper-changing areas to classroom floors and breakrooms—to build a custom scope of work, and a clear written quote will be provided.'
            },
            {
                'q': 'Can HWB deep-clean daycare classroom rugs and carpets so they are dry before morning drop-off?',
                'a': 'Yes. HWB performs after-hours commercial rug and carpet extraction using properly measured child-safe cleaners that leave zero sticky residue, followed by commercial air movers so classroom rugs and hallways dry overnight and are completely ready before children arrive.'
            }
        ],
        'youtube_videos': [
            {
                'id': 'Sw5jpgdRI9Q',
                'title': 'Commercial Daycare Cleaning: Protecting Staff Time & Classrooms',
                'description': 'Hear the real walkthrough story of a 13,000 sq ft daycare preparing for a surprise inspection and how dependable nightly commercial cleaning protects staff time and keeps classrooms fresh.',
                'upload_date': '2026-03-17T15:42:51Z',
                'duration': 'PT3M',
                'thumbnail_url': 'https://i.ytimg.com/vi/Sw5jpgdRI9Q/maxresdefault.jpg',
                'watch_url': 'https://www.youtube.com/watch?v=Sw5jpgdRI9Q'
            },
            {
                'id': 'v3j09NgbKEc',
                'title': 'What Came Out of a "Clean" Daycare Rug: Deep Commercial Extraction',
                'description': 'Watch real after-hours commercial carpet and rug extraction pull trapped dust and soil out of daycare classroom rugs and hallways with zero sticky residue and overnight commercial air movers so rooms are dry before morning drop-off.',
                'upload_date': '2026-11-24T18:26:00Z',
                'duration': 'PT32S',
                'thumbnail_url': 'https://i.ytimg.com/vi/v3j09NgbKEc/maxresdefault.jpg',
                'watch_url': 'https://www.youtube.com/shorts/v3j09NgbKEc',
                'transcript': 'This is what came out of a daycare rug that already looked clean. Daily vacuuming picks up surface crumbs, but kids sit and play directly on these fibers every day. Look at the difference after just one deep commercial extraction pass. Deep extraction pulls trapped dust and soil out of every classroom rug and hallway, leaving soft, fresh carpet with zero sticky residue. Then commercial air movers dry every room overnight so classrooms are completely ready before morning drop-off.'
            },
            {
                'id': 'RIbiqEOpDMM',
                'title': 'After-Hours Daycare Electrostatic Fogging: Toys, Shelves & Mini High Chairs',
                'description': 'Watch HWB crews use commercial electrostatic fogging strictly after hours in empty Texas daycare classrooms to wrap fine, properly measured, child-safe disinfectant mist evenly around toddler toys, classroom shelves, building blocks, feeding trays, cubbies, and mini high chairs with full overnight dry time before morning drop-off.',
                'upload_date': '2026-11-28T18:00:13Z',
                'duration': 'PT34S',
                'thumbnail_url': 'https://i.ytimg.com/vi/RIbiqEOpDMM/maxresdefault.jpg',
                'watch_url': 'https://www.youtube.com/shorts/RIbiqEOpDMM',
                'transcript': 'Try disinfecting hundreds of toddler toys, classroom shelves, and mini high chairs by hand every single night. Wiping handles the main surfaces, but commercial electrostatic fogging wraps fine mist evenly around every corner—covering building blocks, feeding trays, cubbies, and classroom tables—strictly after hours when every room is empty. Using properly measured, child-safe disinfectant with full overnight dry time leaves classrooms fresh and ready before morning drop-off. Subscribe for more real commercial cleaning results.'
            },
            {
                'id': 'KPeC_rPGShE',
                'title': 'After-Hours Daycare Disinfection: ULV Fogging Classrooms, Cubbies & Offices',
                'description': 'Watch HWB crews disinfect empty Texas daycare cubbies, preschool classrooms, toddler hallways, and offices after hours using child-safe EPA-registered products.',
                'upload_date': '2026-11-21T23:32:11Z',
                'duration': 'PT32S',
                'thumbnail_url': 'https://i.ytimg.com/vi/KPeC_rPGShE/maxresdefault.jpg',
                'watch_url': 'https://www.youtube.com/shorts/KPeC_rPGShE'
            },
            {
                'id': 'jLZZVXESN6o',
                'title': 'How Daycares Keep Teachers Focused on Kids, Not Closing Cleanup',
                'description': 'A 31-second look at why school directors choose dependable after-hours commercial cleaning so teachers stay focused on children and classrooms stay inspection-ready.',
                'upload_date': '2026-11-23T17:51:20Z',
                'duration': 'PT31S',
                'thumbnail_url': 'https://i.ytimg.com/vi/jLZZVXESN6o/maxresdefault.jpg',
                'watch_url': 'https://www.youtube.com/shorts/jLZZVXESN6o'
            }
        ]
    },
    'schools-education': {
        'slug': 'schools-education',
        'name': 'Private Schools, K-12 Academies & Campuses',
        'short_name': 'Schools & Campuses',
        'crm_facility_type': 'School',
        'crm_industry': 'Education',
        'db_leads_count': 2150,
        'icon': 'fa-graduation-cap',
        'badge': 'Safe, Dependable School & Campus Cleaning',
        'regulatory_standard': 'Custom Campus Checklists • Proper Chemical Dilution • Strict Nightly Campus Lock-Up',
        'hero_image': '/static/img/hero_facility_school.webp',
        'title': 'Private School & K-12 Campus Cleaning in DFW | HWB Cleaning',
        'h1': 'Private School, Charter & Campus Janitorial Services in DFW',
        'meta_desc': 'Custom nightly cleaning for DFW private and charter schools—background-checked crews, clean classrooms and gyms, and strict campus security.',
        'desc': 'Principals, teachers, and parents notice right away when a school is truly clean. HWB walks the campus with school leadership to build a custom cleaning plan around the bell schedule and after-school activities—using properly measured cleaners (no sticky hallway or classroom floors), keeping student restrooms fresh, and securing every building door and alarm each night.',
        'highlights': [
            'Campus Security & Background-Checked Crews (Uniformed, badged personnel who lock every classroom door, never prop exterior doors open & set the campus alarm)',
            'Clean From the Student, Teacher & Parent Perspective (Spotless front entry glass, wiped student desks & whiteboards, fresh student restrooms & clean gyms)',
            'Correct Chemical Usage & No Sticky Hallway Floors (Proper neutral cleaner dilution plus 4-Color Microfiber Cloths so restroom cloths never touch desks or lunch tables)',
            'Scheduled Around After-School Activities & School Breaks (Nightly care during the school year plus floor stripping, waxing & carpet cleaning over breaks)',
            'Custom Scope of Work Built Around Each Campus (Tailored to classrooms, cafeterias, athletic facilities & weekly schedules)'
        ],
        'faqs': [
            {
                'q': 'How does HWB keep a school campus secure during evening cleaning?',
                'a': 'All school cleaning personnel are background-checked, uniformed, and trained on campus lock-up procedures. Crews check classroom windows, lock interior classroom doors as each wing is completed, never prop exterior doors open, and set the campus security alarm at the end of the shift.'
            },
            {
                'q': 'How does HWB prevent restroom germs from spreading to student desks and cafeteria tables?',
                'a': 'Every technician is trained on proper chemical dilution and follows the 4-Color Microfiber Cloth System: Red cloths are used only for toilets and urinals, Yellow for restroom sinks, Green for cafeteria and breakroom areas, and Blue only for classroom desks, doors, and glass. Neutral floor cleaners are diluted at the exact ratio so hallway and classroom floors are never sticky.'
            },
            {
                'q': 'Can the cleaning plan be customized for both the school year and summer break floor care?',
                'a': 'Yes. HWB walks the campus with school administration to build a custom scope of work covering nightly classroom, restroom, cafeteria, and gym cleaning during the school year, plus scheduled floor stripping, waxing, and carpet extraction during holiday and summer breaks.'
            }
        ]
    },
    'medical-dental': {
        'slug': 'medical-dental',
        'name': 'Medical, Dental & Outpatient Clinics',
        'short_name': 'Medical & Dental Clinics',
        'crm_facility_type': 'Medical',
        'crm_industry': 'Healthcare / Medical',
        'db_leads_count': 445,
        'icon': 'fa-user-doctor',
        'badge': 'Detailed Medical & Dental Office Cleaning',
        'regulatory_standard': 'Patient-First Cleanliness • 4-Color Cloth Separation • Strict Privacy & Suite Security',
        'hero_image': '/static/img/hero_facility_medical.webp',
        'title': 'Medical, Dental & Clinic Cleaning in DFW, TX | HWB Cleaning',
        'h1': 'Medical, Dental & Outpatient Clinic Cleaning in DFW',
        'meta_desc': 'Detailed nightly cleaning for DFW medical and dental offices—spotless waiting rooms and exam areas, residue-free floors, and strict suite security.',
        'desc': 'Patients judge the quality of a medical or dental practice by how clean the waiting room, exam rooms, and patient restrooms look and smell. HWB walks the clinic with practice management to build a custom nightly cleaning plan—using the right surface cleaners, leaving clinic floors clean and never sticky, and securing the suite and alarm every night.',
        'highlights': [
            'Cleaning From the Patient\'s Perspective (Smudge-free check-in glass, dust-free baseboards, spotless exam room sinks & fresh patient restrooms)',
            'Strict 4-Color Microfiber Separation (Red for toilets, Yellow for sinks, Green for breakrooms, Blue for waiting rooms & exam/dental rooms)',
            'Correct Chemical Usage & No Sticky Clinic Floors (Safe surface care for medical/dental chairs plus properly diluted neutral floor cleaner)',
            'Suite Security, Patient Privacy & Nightly Lock-Up (Background-checked crews who respect patient files, lock all doors & arm the suite alarm)',
            'Custom Scope of Work Built Around Each Practice (Tailored to reception lobbies, exam rooms, dental operatories & patient restrooms)'
        ],
        'faqs': [
            {
                'q': 'How does HWB prevent restroom germs from spreading to waiting rooms and exam or dental rooms?',
                'a': 'Every crew follows the 4-Color Microfiber Cloth System: Red cloths are restricted to toilets, Yellow to restroom sinks, Green to staff breakrooms, and Blue exclusively to waiting rooms, check-in desks, and exam rooms. Fresh microfiber mop pads and properly diluted neutral floor cleaner ensure clinic floors stay clean and never sticky.'
            },
            {
                'q': 'How are patient privacy and sensitive equipment protected in a medical or dental office?',
                'a': 'All technicians assigned to medical and dental offices are background-checked and trained to respect patient privacy (never touching charts, monitors, or clinical instruments) and follow a strict nightly lock-up and alarm checklist before leaving the suite.'
            },
            {
                'q': 'Can the cleaning plan be customized around clinic hours and specific treatment rooms?',
                'a': 'Yes. HWB walks the clinic with practice management to build a custom scope of work covering the lobby, check-in counter, patient restrooms, exam rooms, dental operatories, and staff breakroom, and a clear written quote will be provided.'
            }
        ]
    },
    'corporate-offices': {
        'slug': 'corporate-offices',
        'name': 'Corporate Offices & Class-A Buildings',
        'short_name': 'Corporate Offices',
        'crm_facility_type': 'Office',
        'crm_industry': 'Corporate / Office',
        'db_leads_count': 9589,
        'icon': 'fa-building',
        'badge': 'Dependable Nightly Office & Building Cleaning',
        'regulatory_standard': 'Custom Office Checklists • Respect for Desks & Security • Local Crews Within 10 Minutes',
        'hero_image': '/static/img/hero_facility_corporate.webp',
        'title': 'Corporate Office & Building Cleaning in DFW | HWB Cleaning',
        'h1': 'Corporate Office & Commercial Building Cleaning in DFW',
        'meta_desc': 'Dependable nightly office cleaning and day porters in DFW—spotless lobbies, breakrooms, and restrooms, residue-free floors, and strict security.',
        'desc': 'Employees and visiting clients notice right away when lobby glass is smudged, a breakroom sink is dirty, or a restroom is out of paper towels. HWB walks the office with facility management to build a custom cleaning plan—using the right cleaners for every surface (no sticky lobby or breakroom floors), respecting every workstation, and locking up the building securely every night.',
        'highlights': [
            'Cleaning From the Client & Employee Perspective (Streak-free entry glass, dust-free conference tables, spotless breakrooms & stocked restrooms)',
            'Strict Office Security & Respect for Workstations (Background-checked crews who never disturb papers or laptops on desks, re-lock offices & set alarms)',
            'Correct Chemical Usage & No Sticky Lobby or Breakroom Floors (Proper cleaners for wood, glass & stainless steel plus measured neutral floor cleaner)',
            '4-Color Microfiber System (Red for toilets, Yellow for restroom sinks, Green for breakrooms, Blue for office desks & conference rooms)',
            'Custom Scope of Work & Local Crews Within 10 Minutes (Tailored 1x–7x/week schedule with nearby cleaners so nights are never missed)'
        ],
        'faqs': [
            {
                'q': 'How does HWB prevent missed cleanings or crew no-shows in office buildings?',
                'a': 'HWB assigns background-checked cleaning technicians who live within 5 to 10 minutes of the office building, backed by a dedicated local supervisor and digital clock-in verification so the property is never left uncovered.'
            },
            {
                'q': 'How are confidential documents on desks protected and how is the building secured at night?',
                'a': 'Crews are trained never to move papers, files, or electronics on employee desks. Technicians clean around active workstations, re-lock private offices and server/supply doors, never prop exterior doors open, and arm the building alarm at the end of every shift.'
            },
            {
                'q': 'How does HWB keep restroom germs out of breakrooms and conference rooms, and prevent sticky floors?',
                'a': 'HWB enforces a strict 4-Color Microfiber System (Red for toilets, Yellow for restroom sinks, Green for breakrooms, Blue for desks and conference rooms) and measures the exact dilution of neutral floor cleaner so breakroom and lobby floors are always smooth, clean, and never sticky.'
            }
        ],
        'youtube_videos': [
            {
                'id': '3QJE65MVOQo',
                'title': 'Why Commercial Floors Still Feel Sticky After Mopping (Look Inside the Bucket)',
                'description': 'Ever wonder why commercial tile or hallway floors still feel sticky right after mopping? Watch why dirty mop water spreads gray film across the floor and how properly measured neutral cleaner, fresh water, and clean mop heads keep commercial floors bright and never sticky.',
                'upload_date': '2026-11-26T18:00:04Z',
                'duration': 'PT22S',
                'thumbnail_url': 'https://i.ytimg.com/vi/3QJE65MVOQo/maxresdefault.jpg',
                'watch_url': 'https://www.youtube.com/shorts/3QJE65MVOQo',
                'transcript': 'Ever wonder why commercial floors still feel sticky right after mopping? Look inside the mop bucket. When dirty water is not swapped out, every pass just spreads gray film and grime right back across the floor. Properly measured neutral cleaner, fresh water, and clean mop heads keep floors bright and never sticky. Subscribe for more real commercial cleaning tips.'
            }
        ]
    },
    'auto-dealerships': {
        'slug': 'auto-dealerships',
        'name': 'Auto Dealerships & Service Centers',
        'short_name': 'Auto Dealerships',
        'crm_facility_type': 'Automotive',
        'crm_industry': 'Automotive',
        'db_leads_count': 5415,
        'icon': 'fa-car-side',
        'badge': 'Showroom, Customer Lounge & Service Bay Cleaning',
        'regulatory_standard': 'Streak-Free Showroom Floors & Glass • Separate Shop & Showroom Tools • Strict Nightly Security',
        'hero_image': '/static/img/hero_facility_dealership.webp',
        'title': 'Auto Dealership Showroom & Service Cleaning DFW | HWB',
        'h1': 'Auto Dealership Showroom & Service Bay Cleaning in DFW',
        'meta_desc': 'Nightly DFW auto dealership cleaning after closing—streak-free showroom glass and tile (never sticky), customer lounges, and service bays.',
        'desc': 'First impressions sell vehicles and keep service customers coming back. HWB walks the dealership with general management to build a custom nightly cleaning plan after closing hours—keeping showroom glass and high-gloss tile spotless without sticky soap haze, detailing customer waiting lounges and restrooms, scrubbing service drives, and locking up the showroom securely every night.',
        'highlights': [
            'Cleaning From the Car Buyer & Service Customer Perspective (Spotless showroom glass, bright tile floors, clean coffee lounges & fresh restrooms)',
            'No Sticky or Hazy Showroom Tile (Properly measured neutral floor cleaner so glossy showroom floors stay mirror-bright without footprint haze)',
            'Separate Tools for the Service Drive vs. the Showroom (Heavy-duty shop scrubbers kept strictly separate from showroom & lounge microfiber tools)',
            'Showroom Vehicle Care, F&I Privacy & Dealership Security (Careful work around showroom cars, locked F&I offices & full alarm lock-up after closing)',
            'Custom Scope of Work Built Around Dealership Hours (Tailored to the new-car showroom, pre-owned building, customer lounge & service bays)'
        ],
        'faqs': [
            {
                'q': 'Why do glossy dealership showroom floors sometimes look cloudy or feel sticky after mopping, and how does HWB prevent it?',
                'a': 'Cloudy, sticky showroom tile happens when crews use too much soap or mop with dirty water, leaving a film that shows every footprint under bright showroom lights. HWB uses properly diluted neutral pH floor cleaner and clean microfiber pads so showroom tile stays bright, dry, and residue-free.'
            },
            {
                'q': 'How does HWB keep service-department grease out of the sales showroom and protect vehicles and F&I offices at night?',
                'a': 'Service-bay scrubbing equipment is kept completely separate from showroom floor tools, and the 4-Color Microfiber System is used inside the building. Background-checked crews are trained to work safely around showroom vehicles, respect locked Finance (F&I) offices and key boxes, and lock and alarm the dealership every night.'
            },
            {
                'q': 'Can crews clean after late showroom closing hours (8:00 PM or 9:00 PM) with a customized scope for multiple buildings?',
                'a': 'Yes. HWB walks the dealership with management to build a custom scope of work scheduled after sales and service departments close, so the showroom, customer lounge, glass, and restrooms are spotless before morning sales meetings.'
            }
        ]
    },
    'churches-nonprofits': {
        'slug': 'churches-nonprofits',
        'name': 'Churches, Sanctuaries & Places of Worship',
        'short_name': 'Churches & Worship',
        'crm_facility_type': 'Church',
        'crm_industry': 'Religious / Nonprofit',
        'db_leads_count': 438,
        'icon': 'fa-place-of-worship',
        'badge': 'Sanctuary, Nursery & Church Campus Cleaning',
        'regulatory_standard': 'Sunday-Ready Sanctuaries • Child-Safe Nurseries (No Sticky Floors) • Full Campus Lock-Up',
        'hero_image': '/static/img/hero_facility_church.webp',
        'title': 'Church, Sanctuary & Campus Cleaning in DFW, TX | HWB',
        'h1': 'Church, Sanctuary & Religious Campus Cleaning in DFW',
        'meta_desc': 'Flexible DFW church cleaning around worship schedules—welcoming sanctuaries, child-safe nurseries, residue-free floors, and full campus lock-up.',
        'desc': 'Visiting families and members notice right away when the lobby glass is clean, the sanctuary is fresh, and the children\'s nursery feels safe and welcoming. HWB walks the church campus with facility leadership to build a custom cleaning plan around the worship calendar—using child-safe cleaners in nurseries, leaving fellowship hall and classroom floors clean and never sticky, and locking every door across the campus securely.',
        'highlights': [
            'Cleaning From a Visiting Family\'s Perspective (Spotless entry glass, neat lobby coffee area, vacuumed sanctuary seating & fresh restrooms on Sunday morning)',
            'Child-Safe Nursery Care & No Sticky Floors (Gentle low-odor cleaners, properly measured floor cleaner & 4-Color Microfiber Cloth separation)',
            'Respect for Sanctuary Stage Equipment & Campus Security (Careful work around stage sound/video gear, locked church offices & full perimeter door lock-up)',
            'Scheduled Around Sunday Services, Wednesday Nights & Weekday Preschools (Flexible 1x–5x/week cleaning built around the ministry calendar)',
            'Custom Scope of Work Built Around the Stewardship Budget (Clear room-by-room checklist covering sanctuary, nursery, fellowship hall & classrooms)'
        ],
        'faqs': [
            {
                'q': 'How does HWB keep church nurseries safe for infants and prevent sticky fellowship hall or classroom floors?',
                'a': 'HWB uses gentle, low-odor cleaning products in nurseries and children\'s rooms, enforces the 4-Color Microfiber System so restroom cloths never touch cribs, tables, or toys, and measures the exact dilution of neutral floor cleaner so nursery and fellowship hall floors are smooth, clean, and never sticky.'
            },
            {
                'q': 'How is a multi-door church campus kept secure and how is sanctuary sound and video equipment protected?',
                'a': 'All technicians are background-checked and trained never to touch stage soundboards, microphones, instruments, or lighting gear. At the end of each visit, the crew walks the perimeter to verify every exterior door is latched, private offices are locked, and the church security alarm is armed.'
            },
            {
                'q': 'Can the cleaning schedule be customized around Sunday services, Wednesday nights, and special events?',
                'a': 'Yes. HWB walks the campus with church leadership to build a custom scope of work around the worship and event calendar—whether 1x–2x per week for Sunday and mid-week services or 5x per week for churches with weekday preschools.'
            }
        ]
    },
    'warehouses-industrial': {
        'slug': 'warehouses-industrial',
        'name': 'Warehouses, 3PL Logistics & Manufacturing',
        'short_name': 'Warehouses & 3PL',
        'crm_facility_type': 'Warehouse',
        'crm_industry': 'Industrial / Logistics',
        'db_leads_count': 105,
        'icon': 'fa-warehouse',
        'badge': 'In-House Safety Dept • PIT & PPE Trained Crews',
        'regulatory_standard': 'Debris-Free Concrete Floors, Clean Shift Restrooms & In-House Safety Department',
        'hero_image': '/static/img/hero_facility_warehouse.webp',
        'title': 'Warehouse & 3PL Distribution Floor Scrubbing DFW | HWB',
        'h1': 'Warehouse, 3PL Logistics & Industrial Cleaning in DFW',
        'meta_desc': 'Debris-free concrete floor scrubbing, clean shift restrooms and breakrooms, PIT & PPE trained crews, and an in-house Safety Department for DFW warehouses.',
        'desc': 'HWB keeps busy warehouses, 3PL distribution centers, and manufacturing plants across Dallas-Fort Worth clean, safe, and running smoothly. When drivers, shift workers, and visiting clients walk through the facility, they see clean shipping offices, fresh locker rooms and breakrooms, and concrete floors free of pallet splinters, loose nails, and oil slicks. Backed by HWB’s own in-house Safety Department, an on-site walkthrough builds a custom scope of work around 1st, 2nd, or 3rd shift operations.',
        'highlights': [
            'Clean Shipping Offices, Shift Restrooms & Breakrooms: High-traffic warehouse restrooms, locker rooms, driver lounges, and shipping offices are heavily used across shifts. HWB keeps them scrubbed, odor-free, and fully stocked so the workforce and visiting clients walk into a clean facility every day.',
            'Debris-Free Concrete Floors (Protecting Forklift Tires & Preventing Accidents): Loose pallet nails, wood splinters, metal banding, and grit on concrete floors crack expensive forklift and reach-truck tires and create slip-and-trip hazards. HWB sweeps loading docks and scrubs concrete aisles so equipment and personnel stay safe—while keeping shipping office floors free of sticky buildup.',
            'Correct Chemical Usage & 4-Color Microfiber System: HWB uses the right degreaser for warehouse bays and the right neutral cleaner for office floors, plus strict 4-color microfiber cloth separation (Red for toilets/urinals, Yellow for locker room sinks, Green for breakroom tables/microwaves, Blue for shipping offices and glass) so restroom germs never reach breakroom tables.',
            'In-House Safety Department, PIT & PPE Trained Crews + Dock Security: HWB has its own in-house Safety Department. Every warehouse crew is trained in PPE (Personal Protective Equipment) safety—high-visibility vests, steel-toe boots, and eye/ear protection—and PIT (Powered Industrial Truck) safety whenever operating a forklift or ride-on machine around active forklift lanes, while strictly following dock-door, badge, and inventory security rules.'
        ],
        'faqs': [
            {
                'q': 'How does HWB help protect forklift tires and prevent floor accidents?',
                'a': 'Loose wood splinters, pallet nails, bolts, and grit can quickly chunk or crack expensive cushion and pneumatic forklift tires and cause worker slips. HWB sweeps dock bays and staging lanes and runs industrial floor scrubbers to keep concrete aisles clean, dry, and free of debris—while mopping shipping offices with proper dilution so floors are never sticky.'
            },
            {
                'q': 'How are crews trained for safety inside active forklift and industrial facilities?',
                'a': 'HWB has its own in-house Safety Department. Before stepping onto the warehouse floor, crews are trained in PPE safety (high-vis vests, safety glasses, steel-toe footwear) and PIT (Powered Industrial Truck) safety when riding a forklift or operating ride-on equipment around active forklift aisles and loading docks.'
            },
            {
                'q': 'Can a custom scope of work be built around shift schedules and facility security rules?',
                'a': 'Yes. Every warehouse operates differently. HWB walks the building with operations management to build a custom scope of work—covering daily restroom and breakroom cleaning across multiple shifts, scheduled concrete floor scrubbing, and strict badge, gate, and lock-up security around high-value inventory.'
            }
        ],
        'youtube_videos': [
            {
                'id': 'xGupIZMUKoU',
                'title': 'Why Commercial Floor Scrubbers Leave Streaks (Tennant M20/S20 Fix)',
                'description': 'Learn the 5-point pre-shift check HWB crews run on Tennant M20 and Tennant S20 ride-on floor scrubbers across Dallas-Fort Worth and Texas distribution warehouses so concrete aisles dry clean and streak-free on the first pass.',
                'upload_date': '2026-12-08T03:26:12Z',
                'duration': 'PT5M43S',
                'thumbnail_url': 'https://i.ytimg.com/vi/xGupIZMUKoU/maxresdefault.jpg',
                'watch_url': 'https://www.youtube.com/watch?v=xGupIZMUKoU',
                'transcript': 'When a heavy ride-on floor scrubber leaves a wet streak across a concrete warehouse floor, it creates a forklift slip hazard and wastes crew hours going back over the same lane twice. Nine times out of ten, the fix takes under two minutes right on the warehouse floor. Today we walk through the five-point pre-shift check HWB Cleaning Services runs on heavy machines like the Tennant M20 and Tennant S20 across Dallas-Fort Worth and Texas. Check one: inspect and wipe the rear squeegee blade for zip ties, pallet splinters, shrink wrap, or a rounded rubber edge, and flip or replace the blade when worn. Check two: dry sweep concrete aisles first with a ride-on sweeper like the Tennant S20 so dust and splinters do not turn into gray mud or damage forklift tires. Check three: inspect the recovery tank lid rubber gasket, rinse the debris screen, and check the squeegee vacuum hose for tears or loose cuffs. Check four: use a properly measured low-foam commercial concrete degreaser instead of high-foam or excess soap that trips the vacuum shutoff float and leaves sticky film, and check brush bristle wear weekly. Check five: adjust squeegee pitch so the rear blade flexes evenly across the slab and run a 20-foot bone-dry test pass.'
            },
            {
                'id': 'Rxe-kpalSjA',
                'title': 'Scrubbing 24/7 Warehouse Floors with Tennant M20 & S20 Heavy Machines',
                'description': 'Live footage of HWB commercial floor crews scrubbing active concrete warehouse lanes in Dallas-Fort Worth with Tennant M20 and S20 machines.',
                'upload_date': '2018-12-17T21:52:04Z',
                'duration': 'PT17S',
                'thumbnail_url': 'https://i.ytimg.com/vi/Rxe-kpalSjA/maxresdefault.jpg',
                'watch_url': 'https://www.youtube.com/watch?v=Rxe-kpalSjA'
            },
            {
                'id': '-PZHXDu2RJE',
                'title': 'Tennant M20 Scrubbing Dusty Warehouse Dock Floors in One Pass',
                'description': 'Watch a Tennant M20 ride-on sweeper-scrubber clear heavy concrete dust and tire tracks across active Texas warehouse loading bays.',
                'upload_date': '2026-11-21T22:54:00Z',
                'duration': 'PT19S',
                'thumbnail_url': 'https://i.ytimg.com/vi/-PZHXDu2RJE/maxresdefault.jpg',
                'watch_url': 'https://www.youtube.com/shorts/-PZHXDu2RJE'
            }
        ]
    },
    'construction-subdivisions': {
        'slug': 'construction-subdivisions',
        'name': 'Post-Construction & 3-Step Neighborhood Cleanup',
        'short_name': 'Construction & Subdivisions',
        'crm_facility_type': 'Post-Construction',
        'crm_industry': 'Construction',
        'db_leads_count': 1540,
        'icon': 'fa-helmet-safety',
        'badge': 'In-House Safety Dept • 3-Step Street & 3-Phase Interior Clean',
        'regulatory_standard': 'Clear Transit Lines for City Inspections, PPE & PIT Safety & Custom Scope of Work',
        'hero_image': '/static/img/hero_facility_construction.webp',
        'title': '3-Step Subdivision & Post-Construction Clean DFW | HWB',
        'h1': '3-Step Neighborhood & 3-Phase Post-Construction Cleanup in DFW',
        'meta_desc': '3-Step subdivision street and transit line cleanup for land developers plus 3-Phase interior final cleans for General Contractors across DFW.',
        'desc': 'HWB supports land developers, builders, and commercial General Contractors across Dallas-Fort Worth with two dedicated construction cleanup divisions backed by HWB’s own in-house Safety Department. Whether City Inspectors and municipal departments are inspecting active subdivision streets and storm drains, or a project superintendent is preparing a new commercial building for final inspection and handover, PPE and PIT trained crews follow a strict custom scope of work and all site safety rules from start to finish.',
        'highlights': [
            'Division 1 — 3-Step Subdivision & Transit Line Cleanup (For Land Developers & Builders): During active subdivision development, City Inspectors and municipal departments inspect streets, right-of-ways, and storm drains. HWB follows a strict custom scope of work to keep transit lines, streets, and gutters clear of mud, gravel, and construction debris so city inspections pass without delays or citations: Step 1: clearing construction trash and lot debris; Step 2: sweeping streets, curbs, and transit lanes; and Step 3: power washing streets and sidewalks.',
            'Division 2 — 3-Phase Interior Building Final Clean (For General Contractors): HWB takes new commercial buildings from active jobsites to inspection-ready across three stages: Phase 1 (Rough Clean) to clear construction debris and sweep subfloors; Phase 2 (Final Detail Clean) to remove drywall dust from vents, cabinets, fixtures, glass, and floors; and Phase 3 (Final Touch-Up) right before final inspection and Certificate of Occupancy.',
            'Safe Glass Detailing, Correct Chemicals & No Sticky or Cloudy Floors: New surfaces are easy to damage with the wrong tools or harsh chemicals. In Division 2 interior cleans, crews safely remove manufacturer stickers and paint overspray without scratching tempered glass, use properly diluted neutral cleaners so new tile, luxury vinyl, and sealed concrete never dry with a sticky or cloudy film, and use strict 4-color microfiber cloth separation in all new restrooms and breakrooms.',
            'In-House Safety Department, PPE & PIT Trained Crews + Site Security: HWB has its own in-house Safety Department. Every crew member on a subdivision or commercial jobsite is trained in PPE safety (hard hats, high-visibility vests, safety glasses, steel-toe boots), PIT (Powered Industrial Truck) safety around heavy equipment and forklifts, and site-specific safety and lock-up rules—with project-specific Certificates of Insurance (COI) issued promptly.'
        ],
        'faqs': [
            {
                'q': 'What do land developers and project managers care about most in Division 1 (3-Step Subdivision Cleanup)?',
                'a': 'During active development, City Inspectors and other city departments inspect streets, storm drains, and right-of-ways. Developers rely on HWB to follow a strict custom scope of work, keep transit lines and streets free of mud, nails, and construction debris so city inspections pass smoothly, and operate safely around heavy equipment with full PPE and PIT safety training.'
            },
            {
                'q': 'How do HWB crews handle safety and heavy equipment on active jobsites?',
                'a': 'HWB has its own in-house Safety Department. Before entering any subdivision or commercial construction site, crews are trained in full PPE safety (hard hats, high-vis vests, steel-toe boots, eye/ear protection), PIT safety when operating forklifts or working around heavy machinery, and the superintendent’s specific site safety and lock-up rules.'
            },
            {
                'q': 'How are new glass and floors protected during Division 2 (3-Phase Interior Final Cleans)?',
                'a': 'Crews HEPA-vacuum fine drywall dust before wet mopping, use safe non-scratch techniques to remove window stickers and paint specs, and mop with properly diluted neutral floor cleaners and fresh microfiber pads so new floors are never sticky, cloudy, or hazy.'
            }
        ],
        'youtube_videos': [
            {
                'id': 'Z5COKXqF-Wc',
                'title': 'Post-Construction Warehouse Floor Cleaning After Pallet Rack Installation',
                'description': 'Commercial post-construction final floor scrubbing after pallet racking installation for Texas General Contractors.',
                'upload_date': '2018-12-21T21:18:03Z',
                'duration': 'PT16S',
                'thumbnail_url': 'https://i.ytimg.com/vi/Z5COKXqF-Wc/hqdefault.jpg',
                'watch_url': 'https://www.youtube.com/watch?v=Z5COKXqF-Wc'
            },
            {
                'id': 'nDJwRhlX8Qo',
                'title': 'Post-Construction Warehouse Final Clean After Pallet Rack Install',
                'description': 'Vertical walkthrough of a newly built Texas warehouse floor cleared of concrete dust and anchor shavings for final turnover.',
                'upload_date': '2026-11-22T01:25:00Z',
                'duration': 'PT16S',
                'thumbnail_url': 'https://i.ytimg.com/vi/nDJwRhlX8Qo/maxresdefault.jpg',
                'watch_url': 'https://www.youtube.com/shorts/nDJwRhlX8Qo'
            }
        ]
    }
}

@public_bp.route('/', endpoint='index')
def index():
    return render_template('index.html')

@public_bp.route('/about', endpoint='about')
def about():
    return render_template('about.html')

@public_bp.route('/design-system', endpoint='design_system')
@public_bp.route('/design-systems')
@login_required
def design_system():
    return render_template('institutional_design_system.html')

@public_bp.route('/services/janitorial', endpoint='services_janitorial')
def services_janitorial():
    return render_template('janitorial.html')

@public_bp.route('/services/commercial', endpoint='services_commercial')
def services_commercial():
    return render_template('commercial.html')

@public_bp.route('/services/industrial', endpoint='services_industrial')
def services_industrial():
    return render_template('industrial.html')

@public_bp.route('/services/construction', endpoint='services_construction')
def services_construction():
    return render_template('construction.html')

_VERIFIED_GHS_CHEMICALS = [
    {
        'name': 'Zep Pet & Stain Carpet Shampoo',
        'product_id': 'SAFE-001',
        'hazard_level': 'Minimal',
        'intended_use': 'Commercial Carpet & Upholstery Extraction',
        'sds_link': '/static/sds_files/zeppetshampoo.pdf',
    },
    {
        'name': 'EPA Hospital-Grade Neutral Disinfectant (GHS Cat 4)',
        'product_id': 'SAFE-002',
        'hazard_level': 'Low',
        'intended_use': 'Clinical & Restroom High-Touch Disinfection',
        'sds_link': None,
    },
    {
        'name': 'Neutral pH Daily Floor Cleaner (Green Seal GS-37)',
        'product_id': 'SAFE-003',
        'hazard_level': 'Minimal',
        'intended_use': 'Daily VCT, Terrazzo & Sealed Concrete Maintenance',
        'sds_link': None,
    },
    {
        'name': 'Peroxide Multi-Surface Glass & Stainless Cleaner',
        'product_id': 'SAFE-004',
        'hazard_level': 'Minimal',
        'intended_use': 'Streak-Free Interior Glass, Mirrors & Brightwork',
        'sds_link': None,
    },
]

@public_bp.route('/compliance', endpoint='compliance')
def compliance():
    def _verify_sds_link(raw_link):
        link = (raw_link or '').strip()
        if not link:
            return None
        if link.startswith('/static/'):
            rel_static = link[len('/static/'):].lstrip('/')
            abs_static = os.path.normpath(os.path.join(current_app.static_folder, rel_static))
            if abs_static.startswith(os.path.normpath(current_app.static_folder)) and os.path.isfile(abs_static):
                return link
            return None
        return link

    chemicals = []
    seen_ids = set()
    seen_names = set()
    conn = None
    try:
        conn = get_db(current_app.config.get('DATABASE_URL'))
        cur = conn.cursor()
        cur.execute('SELECT name, COALESCE(NULLIF(product_id, \'\'), process_id, \'SAFE-001\') AS product_id, COALESCE(hazard_level, \'Minimal\') AS hazard_level, COALESCE(intended_use, \'Commercial Sanitation\') AS intended_use, sds_link FROM "Chemicals" ORDER BY id ASC')
        rows = cur.fetchall()
        for r in rows or []:
            row_dict = dict(r) if isinstance(r, dict) else {
                'name': r[0],
                'product_id': r[1],
                'hazard_level': r[2],
                'intended_use': r[3],
                'sds_link': r[4],
            }
            pid = (row_dict.get('product_id') or '').strip().upper()
            raw_name = (row_dict.get('name') or '').strip()
            # Normalize lowercase SAFE-001 DB seed name cleanly while avoiding duplicate entries (BUG-197 Track 9)
            if pid == 'SAFE-001' and raw_name.lower() == 'zep pet carpet shampoo':
                raw_name = 'Zep Pet & Stain Carpet Shampoo'
            if (pid and pid in seen_ids) or raw_name.lower() in seen_names:
                continue
            if pid:
                seen_ids.add(pid)
            seen_names.add(raw_name.lower())
            chemicals.append({
                'name': raw_name,
                'product_id': pid or 'SAFE-001',
                'hazard_level': row_dict.get('hazard_level') or 'Minimal',
                'intended_use': row_dict.get('intended_use') or 'Commercial Sanitation',
                'sds_link': _verify_sds_link(row_dict.get('sds_link')),
            })
    except Exception:
        pass
    finally:
        if conn:
            conn.close()

    for fallback_c in _VERIFIED_GHS_CHEMICALS:
        pid = (fallback_c.get('product_id') or '').strip().upper()
        name_low = fallback_c['name'].lower()
        if (pid and pid in seen_ids) or name_low in seen_names:
            continue
        if pid:
            seen_ids.add(pid)
        seen_names.add(name_low)
        chemicals.append({
            **fallback_c,
            'sds_link': _verify_sds_link(fallback_c.get('sds_link')),
        })

    return render_template('compliance.html', chemicals=chemicals)

@public_bp.route('/ehsq', endpoint='ehsq')
def ehsq():
    chemical_count = len(_VERIFIED_GHS_CHEMICALS)
    safety_incidents = []
    conn = None
    try:
        conn = get_db(current_app.config.get('DATABASE_URL'))
        cur = conn.cursor()
        cur.execute('SELECT COUNT(*) FROM "Chemicals"')
        row = cur.fetchone()
        db_count = (row['count'] if isinstance(row, dict) else row[0]) if row else 0
        if db_count and db_count > chemical_count:
            chemical_count = db_count
        cur.execute('SELECT incident_date, incident_type, description, status FROM "SafetyIncidents" ORDER BY incident_date DESC LIMIT 20')
        for r in cur.fetchall():
            if isinstance(r, dict):
                safety_incidents.append({
                    'date': str(r.get('incident_date') or ''),
                    'category': r.get('incident_type') or 'Safety',
                    'description': r.get('description') or '',
                    'severity': r.get('status') or 'Low',
                })
            else:
                safety_incidents.append({
                    'date': str(r[0] or ''),
                    'category': r[1] or 'Safety',
                    'description': r[2] or '',
                    'severity': r[3] or 'Low',
                })
    except Exception:
        pass
    finally:
        if conn:
            conn.close()
    return render_template('ehsq.html', incidents=safety_incidents, chemical_count=chemical_count)

@public_bp.route('/methodology', endpoint='methodology')
def methodology():
    return render_template('methodology.html')


@public_bp.route('/insights', endpoint='insights_index')
def insights_index():
    """Public Commercial Cleaning Insights & Operator Guides Hub (BUG-205)."""
    from core.services.insights_catalog import INSIGHTS_AUTHOR, get_all_insights
    return render_template(
        'insights_index.html',
        articles=get_all_insights(),
        author=INSIGHTS_AUTHOR,
    )


@public_bp.route('/insights/<slug>', endpoint='insight_article')
def insight_article(slug: str):
    """Individual Operator Insight Article with Article + Person + BreadcrumbList Schema (BUG-205)."""
    from core.services.insights_catalog import (
        INSIGHTS_AUTHOR,
        get_all_insights,
        get_insight_by_slug,
    )
    article = get_insight_by_slug(slug)
    if not article:
        abort(404)
    related = [a for a in get_all_insights() if a['slug'] != article['slug']]
    return render_template(
        'insight_article.html',
        article=article,
        author=INSIGHTS_AUTHOR,
        related_articles=related,
    )

@public_bp.route('/privacy-policy', endpoint='privacy_policy')
def privacy_policy():
    return render_template('privacy_policy.html')

@public_bp.route('/accessibility', endpoint='accessibility_statement')
def accessibility_statement():
    """Official ADA Title III & WCAG 2.2 AA Accessibility Statement."""
    return render_template('accessibility.html')

@public_bp.route('/accessibility.html', endpoint='accessibility_statement_legacy_redirect')
def accessibility_statement_legacy_redirect():
    """BUG-203: 301 redirect legacy .html alias to canonical /accessibility."""
    return redirect(url_for('public.accessibility_statement'), code=301)

@public_bp.route('/contact', endpoint='contact')
@public_bp.route('/contact-us')
def contact():
    """Contact entry point routing to commercial quote intake."""
    return redirect(url_for('public.get_quote'), code=301)

@public_bp.route('/terms', endpoint='terms_of_service')
def terms_of_service():
    """Official SigmaFidelity™ Terms of Service view (Texas Collin County Jurisdiction & SOC 2 PI1.1)."""
    return render_template('terms.html')

@public_bp.route('/terms-of-service', endpoint='terms_of_service_legacy_redirect')
def terms_of_service_legacy_redirect():
    """BUG-203: 301 redirect legacy /terms-of-service alias to canonical /terms."""
    return redirect(url_for('public.terms_of_service'), code=301)

@public_bp.route('/fcra-disclosure', endpoint='fcra_disclosure')
def fcra_disclosure():
    """Standalone Consumer Report Disclosure pursuant to 15 U.S.C. § 1681b(b)(2)(A)(i)."""
    return render_template('fcra_disclosure.html')

@public_bp.route('/unsubscribe/<tracking_token>', methods=['GET', 'POST'], endpoint='unsubscribe_token')
@public_bp.route('/unsubscribe', methods=['GET', 'POST'], endpoint='unsubscribe_direct')
def unsubscribe(tracking_token=None):
    """
    CAN-SPAM Act (15 U.S.C. § 7701), Texas Anti-Spam (Tex. Bus. & Com. Code § 321),
    and SOC 2 Privacy Criteria P2.1 (Choice & Consent) automated opt-out handler.
    Permanently marks lead as Do Not Call (DNC) / Unsubscribed, cancels pending outbox messages,
    and displays enterprise compliance confirmation.
    """
    conn = None
    audit_ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    
    if request.method == 'POST' and not tracking_token:
        raw_email = (request.form.get('email') or (request.get_json(silent=True) or {}).get('email') or '').strip().lower()
        if not raw_email or '@' not in raw_email:
            return render_template('unsubscribe_success.html', unsubscribed=False, error_msg="Please provide a valid corporate email address.")
        
        try:
            conn = get_db(current_app.config['DATABASE_URL'])
            with conn.cursor() as cur:
                cur.execute('''
                    INSERT INTO "EmailSuppressionList" (email_lower, reason, source)
                    VALUES (%s, 'UNSUBSCRIBED', 'PUBLIC_UNSUBSCRIBE_FORM')
                    ON CONFLICT (email_lower) DO NOTHING;
                ''', (raw_email,))

                cur.execute('''
                    UPDATE "Leads"
                    SET status = CASE WHEN status = 'Do Not Call (DNC)' OR is_dnc = TRUE THEN 'Do Not Call (DNC)' ELSE 'Unsubscribed' END,
                        campaign_ready = FALSE,
                        email_hygiene_status = 'DO_NOT_EMAIL',
                        updated_at = CURRENT_DATE
                    WHERE LOWER(email) = %s;
                ''', (raw_email,))
                
                cur.execute('''
                    UPDATE "CampaignRecipients"
                    SET status = 'UNSUBSCRIBED', updated_at = CURRENT_TIMESTAMP
                    WHERE LOWER(recipient_email) = %s;
                ''', (raw_email,))
                
                cur.execute('''
                    UPDATE "PendingOutbox"
                    SET status = 'CANCELLED'
                    WHERE LOWER(recipient) = %s AND status = 'PENDING';
                ''', (raw_email,))
            conn.commit()
        except Exception as e:
            if conn:
                try: conn.rollback()
                except Exception: pass
            current_app.logger.error(f"[UNSUBSCRIBE DIRECT ERROR] {e}")
        finally:
            if conn:
                try: conn.close()
                except Exception: pass
                
        return render_template('unsubscribe_success.html', 
                               unsubscribed=True, 
                               email=raw_email, 
                               audit_timestamp=audit_ts, 
                               token_ref="MANUAL_DIRECT_FORM")
                               
    if tracking_token:
        found_email = None
        lead_id = None
        try:
            conn = get_db(current_app.config['DATABASE_URL'])
            with conn.cursor() as cur:
                cur.execute('''
                    SELECT id, lead_id, recipient_email, facility_name
                    FROM "CampaignRecipients"
                    WHERE tracking_token = %s;
                ''', (tracking_token,))
                recip_row = cur.fetchone()
                
                if recip_row:
                    found_email = recip_row['recipient_email'] if isinstance(recip_row, dict) else recip_row[2]
                    lead_id = recip_row['lead_id'] if isinstance(recip_row, dict) else recip_row[1]
                    
                    cur.execute('''
                        UPDATE "CampaignRecipients"
                        SET status = 'UNSUBSCRIBED', updated_at = CURRENT_TIMESTAMP
                        WHERE tracking_token = %s OR LOWER(recipient_email) = LOWER(%s);
                    ''', (tracking_token, found_email))
                else:
                    cur.execute('''
                        SELECT id, recipient, recipient_id
                        FROM "PendingOutbox"
                        WHERE tracking_token = %s;
                    ''', (tracking_token,))
                    outbox_row = cur.fetchone()
                    if outbox_row:
                        found_email = outbox_row['recipient'] if isinstance(outbox_row, dict) else outbox_row[1]
                        lead_id = outbox_row['recipient_id'] if isinstance(outbox_row, dict) else outbox_row[2]
                
                if found_email:
                    unsub_source = 'RFC8058_ONE_CLICK_POST' if request.method == 'POST' else 'ONE_CLICK_TOKEN'
                    cur.execute('''
                        INSERT INTO "EmailSuppressionList" (email_lower, reason, source)
                        VALUES (LOWER(TRIM(%s)), 'UNSUBSCRIBED', %s)
                        ON CONFLICT (email_lower) DO UPDATE SET source = EXCLUDED.source;
                    ''', (found_email, unsub_source))

                    cur.execute('''
                        UPDATE "Leads"
                        SET status = CASE WHEN status = 'Do Not Call (DNC)' OR is_dnc = TRUE THEN 'Do Not Call (DNC)' ELSE 'Unsubscribed' END,
                            campaign_ready = FALSE,
                            email_hygiene_status = 'DO_NOT_EMAIL',
                            notes = CASE 
                                WHEN notes IS NULL OR TRIM(notes) = '' THEN 
                                    '[' || TO_CHAR(CURRENT_DATE, 'MM/DD/YYYY') || '] Contact clicked email unsubscribe link. Suppressed from all future marketing.'
                                ELSE 
                                    notes || E'\n[' || TO_CHAR(CURRENT_DATE, 'MM/DD/YYYY') || '] Contact clicked email unsubscribe link. Suppressed from all future marketing.'
                            END,
                            updated_at = CURRENT_DATE
                        WHERE LOWER(email) = LOWER(%s) OR (id = %s AND %s IS NOT NULL);
                    ''', (found_email, lead_id, lead_id))
                    
                    cur.execute('''
                        UPDATE "PendingOutbox"
                        SET status = 'CANCELLED'
                        WHERE (LOWER(recipient) = LOWER(%s) OR tracking_token = %s) AND status = 'PENDING';
                    ''', (found_email, tracking_token))
                    
                    if lead_id:
                        cur.execute('''
                            INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, timestamp)
                            VALUES (%s, 'Lead', 'Unsubscribed', %s, CURRENT_TIMESTAMP);
                        ''', (lead_id, f"Lead opted out via 1-click unsubscribe token ({tracking_token[:8]}...). Suppressed from all future campaigns."))
                        
            if conn:
                conn.commit()
        except Exception as e:
            if conn:
                try: conn.rollback()
                except Exception: pass
            current_app.logger.error(f"[UNSUBSCRIBE TOKEN ERROR] {e}")
        finally:
            if conn:
                try: conn.close()
                except Exception: pass

        if found_email:
            return render_template('unsubscribe_success.html',
                                   unsubscribed=True,
                                   email=found_email,
                                   audit_timestamp=audit_ts,
                                   token_ref=tracking_token[:16] + "...",
                                   tracking_token=tracking_token)

    return render_template('unsubscribe_success.html', unsubscribed=False, error_msg=None)


@public_bp.route('/api/v1/unsubscribe/reason', methods=['POST'])
def api_unsubscribe_reason():
    """
    Captures post-unsubscribe intelligence survey without server/proxy false positives.
    Records whether facility uses in-house employees, has active vendor contract, or is not interested.
    Supports both tokenized 1-click links and direct manual form submissions.
    """
    data = request.get_json(silent=True) or request.form
    token = (data.get('token') or '').strip()
    email_val = (data.get('email') or '').strip().lower()
    reason = (data.get('reason') or '').strip()

    if not reason or (not token and not email_val):
        return jsonify({'status': 'error', 'message': 'Missing token/email or reason'}), 400

    conn = None
    try:
        conn = get_db(current_app.config['DATABASE_URL'])
        with conn.cursor() as cur:
            lead_id = None
            email = email_val

            if token:
                cur.execute('''
                    SELECT lead_id, recipient_email FROM "CampaignRecipients" WHERE tracking_token = %s
                    UNION
                    SELECT recipient_id, recipient FROM "PendingOutbox" WHERE tracking_token = %s
                    LIMIT 1;
                ''', (token, token))
                row = cur.fetchone()
                if row:
                    lead_id = row['lead_id'] if isinstance(row, dict) else row[0]
                    email = (row['recipient_email'] if isinstance(row, dict) else row[1]) or email_val

            if not lead_id and email:
                cur.execute('SELECT id FROM "Leads" WHERE LOWER(email) = LOWER(%s) LIMIT 1;', (email,))
                lead_row = cur.fetchone()
                if lead_row:
                    lead_id = lead_row['id'] if isinstance(lead_row, dict) else lead_row[0]

            reason_desc = ""
            delivery_model = None

            if reason == 'employees':
                delivery_model = 'IN_HOUSE_STAFF'
                reason_desc = "Uses in-house employees / staff (Corporate operational model)"
            elif reason == 'contract':
                delivery_model = 'OUTSOURCED_CONTRACT'
                reason_desc = "Has active contract with cleaning company (Future requote target)"
            elif reason == 'not_interested':
                reason_desc = "Not interested in commercial cleaning services"
            else:
                reason_desc = f"Other: {reason}"

            if lead_id or email:
                cur.execute('''
                    UPDATE "Leads"
                    SET cleaning_delivery_model = COALESCE(%s, cleaning_delivery_model),
                        notes = CASE 
                            WHEN notes IS NULL OR TRIM(notes) = '' THEN 
                                '[' || TO_CHAR(CURRENT_DATE, 'MM/DD/YYYY') || '] Unsubscribe Feedback: ' || %s
                            ELSE 
                                notes || E'\n[' || TO_CHAR(CURRENT_DATE, 'MM/DD/YYYY') || '] Unsubscribe Feedback: ' || %s
                        END,
                        updated_at = CURRENT_DATE
                    WHERE (id = %s AND %s IS NOT NULL) OR LOWER(email) = LOWER(%s);
                ''', (delivery_model, reason_desc, reason_desc, lead_id, lead_id, email))

                if lead_id:
                    cur.execute('''
                        INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, timestamp)
                        VALUES (%s, 'Lead', 'Unsubscribe Reason Survey', %s, CURRENT_TIMESTAMP);
                    ''', (lead_id, f"Opt-Out Feedback Recorded: {reason_desc}"))

            conn.commit()
            return jsonify({'status': 'success', 'message': 'Preference recorded successfully.'})
    except Exception as e:
        if conn:
            try: conn.rollback()
            except Exception: pass
        current_app.logger.error(f"[UNSUBSCRIBE REASON ERROR] {e}")
        return jsonify({'status': 'error', 'message': 'Failed to save reason'}), 500
    finally:
        if conn:
            try: conn.close()
            except Exception: pass


@public_bp.route('/capability-statement', endpoint='capability_statement')
def capability_statement():
    """Official 2026 Single-Sheet Capability Statement view & PDF printout."""
    return render_template('capability_statement.html')

@public_bp.route('/capability', endpoint='capability_statement_legacy_redirect')
def capability_statement_legacy_redirect():
    """BUG-203: 301 redirect legacy /capability alias to canonical /capability-statement."""
    return redirect(url_for('public.capability_statement'), code=301)

@public_bp.route('/signature', endpoint='signature_vault')
@public_bp.route('/my-signature')
@login_required
def signature_vault():
    """Official 2026 Executive Email Signature portal for Outlook & mobile clients (SOC 2 Protected)."""
    return render_template('executive_signature.html')

APPLICATION_MANUAL_FILE = 'hwb-qms-7.5_backoffice_and_crm_management_sop.html'

def user_has_master_qms_clearance(user) -> bool:
    """
    Evaluates whether the user is authorized to view the full ISO 9001 QMS master catalog.
    By default, standard staff/operators are strictly restricted to the Application Manual.
    Master QMS access requires Executive/Admin role or explicit 'qms:master'/'qms:all' permission.
    """
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    user_role = getattr(user, 'role', '')
    user_name = getattr(user, 'username', '')
    if user_role in ['Executive', 'Admin'] or user_name == 'admin':
        return True
    
    if hasattr(user, 'has_permission') and user.has_permission('qms', 'view'):
        return True
    
    custom_perms = getattr(user, 'custom_permissions', {})
    if isinstance(custom_perms, str):
        try:
            custom_perms = json.loads(custom_perms)
        except Exception:
            custom_perms = {}
            
    if isinstance(custom_perms, dict):
        qms_perm = custom_perms.get('qms')
        if isinstance(qms_perm, dict):
            return bool(qms_perm.get('master') or qms_perm.get('all') or qms_perm.get('entire') or qms_perm.get('view'))
        if isinstance(qms_perm, (list, tuple, set)):
            return any(k in qms_perm for k in ['master', 'all', 'entire', 'view'])
            
    return False


WORKSPACE_CHAPTER_MAP = {
    # Chapter 1: Login & Getting Started
    'login': ('chapter-1', 'Getting Started & Login', 'general'),
    'session': ('chapter-1', 'Session Security & Getting Started', 'general'),
    'general': ('chapter-1', 'Getting Started & General Help', 'general'),
    'home': ('chapter-1', 'Getting Started & Login', 'general'),

    # Chapter 2: Leads & CRM
    'leads': ('chapter-2', 'Commercial Leads & CRM', 'leads'),
    'lead': ('chapter-2', 'Commercial Leads & CRM', 'leads'),
    'accounts': ('chapter-2', 'Client Accounts & CRM', 'leads'),
    'clients': ('chapter-2', 'Client Accounts & CRM', 'leads'),
    'sales_desk': ('chapter-2', 'Calling Desk & CRM', 'leads'),
    'sales-desk': ('chapter-2', 'Calling Desk & CRM', 'leads'),
    'crm': ('chapter-2', 'Commercial Leads & CRM', 'leads'),

    # Chapter 3: Bidding & Price Estimating
    'construction_bids': ('chapter-3', 'Commercial Construction Bids', 'bids'),
    'general_contractors': ('chapter-3', 'General Contractors Directory', 'bids'),
    'institutional_bids': ('chapter-3', 'Institutional Bidding & Cooperatives', 'bids'),
    'programs': ('chapter-3', 'Certifications & Programs', 'bids'),
    'bids': ('chapter-3', 'Bidding & Price Estimating', 'bids'),
    'calculator': ('chapter-3', 'Estimating Calculator', 'bids'),
    'capability_statement': ('chapter-3', 'Commercial Capability Statement', 'bids'),
    'capability-statement': ('chapter-3', 'Commercial Capability Statement', 'bids'),
    'takeoff': ('chapter-3', 'Commercial Takeoffs', 'bids'),

    # Chapter 4: Customer Outreach & Calendar Walkthroughs
    'marketing': ('chapter-4', 'Marketing & Email Outreach', 'outreach'),
    'outbox': ('chapter-4', 'Customer Outreach & Pending Outbox', 'outreach'),
    'campaigns': ('chapter-4', 'Marketing Campaigns', 'outreach'),
    'walkthroughs': ('chapter-4', 'Walkthroughs & Bookings', 'outreach'),
    'bookings': ('chapter-4', 'Calendar Bookings', 'outreach'),
    'email': ('chapter-4', 'Customer Outreach & Emailing', 'outreach'),

    # Chapter 5: Cleaning Staff, Schedules & Safety
    'workforce': ('chapter-5', 'Workforce & Field Operations', 'cleaning'),
    'safety': ('chapter-5', 'Jobsite Safety & EHSQ', 'cleaning'),
    'monitor': ('chapter-5', 'Live Shift Dispatch & Monitoring', 'cleaning'),
    'dispatch': ('chapter-5', 'Live Shift Dispatch & Monitoring', 'cleaning'),
    'scope': ('chapter-5', 'Scopes of Work Matrix', 'cleaning'),
    'mobile': ('chapter-5', 'Technician Mobile App & Field Work', 'cleaning'),
    'cleaning': ('chapter-5', 'Cleaning Steps & Field Standards', 'cleaning'),
    'technician': ('chapter-5', 'Technician Mobile App & Field Work', 'cleaning'),

    # Chapter 6: User Accounts & System Administration
    'users': ('chapter-6', 'User Accounts & Administration', 'users'),
    'user': ('chapter-6', 'User Accounts & Administration', 'users'),
    'settings': ('chapter-6', 'System Administration & Settings', 'users'),
    'executive': ('chapter-6', 'Executive Command & Administration', 'users'),
    'it_department': ('chapter-6', 'Systems Hub & IT Administration', 'users'),
    'it_telemetry': ('chapter-6', 'Systems Telemetry & Architecture', 'users'),
    'lab': ('chapter-6', 'Systems Sandbox & Lab', 'users'),
    'sigmajan_lab': ('chapter-6', 'Systems Sandbox & Lab', 'users'),
    'admin_master': ('chapter-6', 'Master Administration', 'users'),
}

LEGACY_QMS_FILE_ALIASES = {
    'hwb-qms-7.6_backend_architecture.html': 'hwb-qms-7.6_backend_architecture_and_enterprise_standards_sop.html',
    'website_improvement_sop.html': 'hwb-qms-7.5_website_improvement_sop.html',
    'hwb-qms-11.10_v2.0,_neural_token_conservation_and_cli_efficiency_sop.html': 'hwb-qms-11.10_neural_token_conservation_and_cli_efficiency_sop.html',
}


def _resolve_canonical_qms_filename(filename: str) -> str:
    """Normalizes legacy Title-Case or duplicate QMS filenames to canonical snake_case."""
    raw = (filename or '').strip()
    lower = raw.lower()
    if lower in LEGACY_QMS_FILE_ALIASES:
        return LEGACY_QMS_FILE_ALIASES[lower]
    snake = lower.replace(' ', '_')
    if snake in LEGACY_QMS_FILE_ALIASES:
        return LEGACY_QMS_FILE_ALIASES[snake]
    qms_root = os.path.join(current_app.root_path, 'static', 'qms')
    if not os.path.exists(os.path.join(qms_root, raw)) and os.path.exists(os.path.join(qms_root, snake)):
        return snake
    return raw


def _load_canonical_qms_index(index_path: str) -> list:
    """Loads qms_index.json with strict canonical deduplication and filesystem verification (BUG-148)."""
    if not os.path.exists(index_path):
        return []
    qms_root = os.path.join(current_app.root_path, 'static', 'qms')
    with open(index_path, 'r', encoding='utf-8') as f:
        raw_sops = json.load(f)
    seen_files = set()
    canonical_sops = []
    for sop in raw_sops:
        fn = (sop.get('file') or '').strip()
        if not fn or not fn.endswith('.html') or '-desktop-' in fn.lower():
            continue
        fn_key = fn.lower()
        if fn_key in seen_files:
            continue
        if os.path.exists(qms_root) and not os.path.isfile(os.path.join(qms_root, fn)):
            continue
        seen_files.add(fn_key)
        canonical_sops.append(sop)
    return canonical_sops


@public_bp.route('/manual/app', endpoint='application_manual')
@public_bp.route('/manual/application', endpoint='application_manual_alias')
@login_required
def application_manual():
    """
    Direct endpoint for the Application Manual.
    Authorized for all active employees to access their backoffice software operating instructions.
    Detects the user's active workspace and deep-links directly to the relevant chapter.
    """
    user_role = getattr(current_user, 'role', 'Operator')
    user_name = getattr(current_user, 'username', '')
    is_exec = user_role in ['Executive', 'Admin'] or user_name == 'admin'
    has_master_qms = user_has_master_qms_clearance(current_user)

    target_chapter = None
    target_chapter_title = None
    canonical_topic = None

    # 1. Direct query parameter inspection
    topic_param = (
        request.args.get('topic') or 
        request.args.get('view') or 
        request.args.get('from_view') or 
        request.args.get('chapter')
    )
    if topic_param:
        key = topic_param.strip().lower()
        if key in WORKSPACE_CHAPTER_MAP:
            target_chapter, target_chapter_title, canonical_topic = WORKSPACE_CHAPTER_MAP[key]
        elif key.startswith('chapter-'):
            target_chapter = key
            for v in WORKSPACE_CHAPTER_MAP.values():
                if v[0] == key:
                    target_chapter_title = v[1]
                    canonical_topic = v[2]
                    break

    # 2. Referrer detection fallback if no query param provided
    if not target_chapter and request.referrer:
        try:
            parsed = urllib.parse.urlparse(request.referrer)
            q_params = urllib.parse.parse_qs(parsed.query)
            view_val = q_params.get('view', [None])[0]
            if view_val and view_val.strip().lower() in WORKSPACE_CHAPTER_MAP:
                target_chapter, target_chapter_title, canonical_topic = WORKSPACE_CHAPTER_MAP[view_val.strip().lower()]
            else:
                path = parsed.path.lower()
                for k, v in WORKSPACE_CHAPTER_MAP.items():
                    if f"/{k}" in path:
                        target_chapter, target_chapter_title, canonical_topic = v
                        break
            
            # If detected from referrer, redirect with explicit anchor so the browser scrolls smoothly
            if target_chapter:
                return redirect(url_for('public.application_manual', topic=canonical_topic, _anchor=target_chapter))
        except Exception:
            pass

    sops_by_dept = {}
    if has_master_qms:
        try:
            index_path = os.path.join(current_app.root_path, 'qms_index.json')
            if os.path.exists(index_path):
                sops = _load_canonical_qms_index(index_path)
                for sop in sops:
                    dept = sop['dept']
                    tier = sop.get('access_tier', 'STAFF')
                    if (dept == 'ACCOUNTING' or tier == 'EXECUTIVE') and not is_exec:
                        continue
                    if dept not in sops_by_dept:
                        sops_by_dept[dept] = []
                    sops_by_dept[dept].append(sop)
                for dept in sops_by_dept:
                    sops_by_dept[dept].sort(key=lambda x: x.get('title', '').lower())
        except Exception:
            pass

    return render_template(
        'application_manual.html',
        has_master_qms=has_master_qms,
        is_exec=is_exec,
        is_app_manual=True,
        active_file='application_manual',
        sops_by_dept=sops_by_dept,
        target_chapter=target_chapter,
        target_chapter_title=target_chapter_title,
        canonical_topic=canonical_topic
    )


@public_bp.route('/manual', endpoint='manual_index')
@login_required
def manual_index():
    """
    Controlled Operating Manual Index (SOC 2 & ISO 9001 Protected).
    By default, employees without master QMS security level only see the Application Manual.
    Users with master QMS clearance see the entire company catalog.
    """
    user_role = getattr(current_user, 'role', 'Operator')
    user_name = getattr(current_user, 'username', '')
    is_exec = user_role in ['Executive', 'Admin'] or user_name == 'admin'
    has_master_qms = user_has_master_qms_clearance(current_user)

    # Basic QMS access: non-executives must have explicit qms view permission
    if not is_exec and hasattr(current_user, 'has_permission') and not current_user.has_permission('qms', 'view'):
        log_security_event(
            event_category='ACCESS_CONTROL',
            event_action='UNAUTHORIZED_MANUAL_ACCESS',
            severity='WARNING',
            user_id=getattr(current_user, 'id', None),
            username=user_name,
            endpoint=request.path,
            status_code=403,
            details={'role': user_role, 'reason': 'qms_view_permission_denied'}
        )
        abort(403)

    try:
        index_path = os.path.join(current_app.root_path, 'qms_index.json')
        if not os.path.exists(index_path):
            index_path = 'qms_index.json'
        sops = _load_canonical_qms_index(index_path)

        sops_by_dept = {}
        today_date = datetime.now().strftime("%m-%d-%Y")
        today_sops = []

        for sop in sops:
            dept = sop['dept']
            tier = sop.get('access_tier', 'STAFF')
            sop_file = sop.get('file', '')

            # Default Employee Restriction:
            # If user does not have master QMS clearance, only the Application Manual is visible.
            if not has_master_qms:
                if sop_file.lower() != APPLICATION_MANUAL_FILE.lower():
                    continue

            # Role Partitioning: Non-executives cannot view Executive Tier or Accounting docs
            if (dept == 'ACCOUNTING' or tier == 'EXECUTIVE') and not is_exec:
                continue

            if dept not in sops_by_dept:
                sops_by_dept[dept] = []
            sops_by_dept[dept].append(sop)
            if sop.get('date') == today_date:
                today_sops.append(sop)

        for dept in sops_by_dept:
            sops_by_dept[dept].sort(key=lambda x: x.get('title', '').lower())

        return render_template(
            'qms_manual_index.html',
            sops_by_dept=sops_by_dept,
            today_sops=today_sops,
            has_master_qms=has_master_qms,
            app_manual_file=APPLICATION_MANUAL_FILE
        )
    except HTTPException:
        raise
    except Exception as e:
        return f"QMS Index Error: {e}"


@public_bp.route('/manual/<path:filename>', endpoint='view_sop')
@login_required
def view_sop(filename):
    """
    Controlled Document Reader (SOC 2 & ISO 9001 Protected).
    Enforces authentication, single-origin containment, and role-based authorization.
    Standard employees are strictly authorized for the Application Manual.
    Master QMS documents require elevated clearance.
    """
    user_role = getattr(current_user, 'role', 'Operator')
    user_name = getattr(current_user, 'username', '')
    is_exec = user_role in ['Executive', 'Admin'] or user_name == 'admin'
    has_master_qms = user_has_master_qms_clearance(current_user)

    # Security Guardrail: Prevent directory traversal
    if '..' in filename or filename.startswith('/'):
        log_security_event(
            event_category='ACCESS_CONTROL',
            event_action='PATH_TRAVERSAL_ATTEMPT',
            severity='WARNING',
            user_id=getattr(current_user, 'id', None),
            username=user_name,
            endpoint=request.path,
            status_code=400,
            details={'attempted_file': filename}
        )
        abort(400)

    filename = _resolve_canonical_qms_filename(filename)
    is_app_manual = filename.lower() == APPLICATION_MANUAL_FILE.lower()

    # Default Employee Isolation: Non-executives without elevated master QMS clearance
    # are strictly restricted to the Application Manual.
    if not has_master_qms and not is_app_manual:
        log_security_event(
            event_category='ACCESS_CONTROL',
            event_action='UNAUTHORIZED_MANUAL_ACCESS',
            severity='WARNING',
            user_id=getattr(current_user, 'id', None),
            username=user_name,
            endpoint=request.path,
            status_code=403,
            details={'attempted_file': filename, 'role': user_role, 'reason': 'master_qms_security_level_required'}
        )
        abort(403)

    # Check document classification in qms_index.json
    index_path = os.path.join(current_app.root_path, 'qms_index.json')
    if not os.path.exists(index_path):
        index_path = 'qms_index.json'
    
    doc_entry = None
    try:
        sops = _load_canonical_qms_index(index_path)
        for s in sops:
            if s.get('file', '').lower() == filename.lower():
                doc_entry = s
                break
    except Exception:
        pass

    if doc_entry:
        dept = doc_entry.get('dept', '')
        tier = doc_entry.get('access_tier', 'STAFF')
        if (dept == 'ACCOUNTING' or tier == 'EXECUTIVE') and not is_exec:
            log_security_event(
                event_category='ACCESS_CONTROL',
                event_action='UNAUTHORIZED_MANUAL_ACCESS',
                severity='WARNING',
                user_id=getattr(current_user, 'id', None),
                username=user_name,
                ip_address=extract_client_ip(),
                endpoint=request.path,
                status_code=403,
                details={'attempted_file': filename, 'document_id': doc_entry.get('id'), 'required_tier': 'EXECUTIVE'}
            )
            abort(403)

    try:
        content = None
        # 1. Direct local filesystem read
        local_qms_path = os.path.join(current_app.root_path, 'static', 'qms', filename)
        if os.path.exists(local_qms_path):
            with open(local_qms_path, 'r', encoding='utf-8', errors='replace') as f:
                content = f.read()
        else:
            # 2. Network microservice fallback
            try:
                response = requests.get(f"http://compliance/qms/{filename}", timeout=2)
                if response.status_code == 200:
                    content = response.text
            except Exception:
                pass

        if content is None:
            return f"QMS Error: Document not found ({filename})", 404

        sops_by_dept = {}
        try:
            sops = _load_canonical_qms_index(index_path)
            for sop in sops:
                dept = sop['dept']
                tier = sop.get('access_tier', 'STAFF')
                sop_file = sop.get('file', '')

                # Default Employee Restriction for sidebar
                if not has_master_qms:
                    if sop_file.lower() != APPLICATION_MANUAL_FILE.lower():
                        continue

                if (dept == 'ACCOUNTING' or tier == 'EXECUTIVE') and not is_exec:
                    continue
                if dept not in sops_by_dept:
                    sops_by_dept[dept] = []
                sops_by_dept[dept].append(sop)
            for dept in sops_by_dept:
                sops_by_dept[dept].sort(key=lambda x: x.get('title', '').lower())
        except Exception:
            pass

        return render_template(
            'qms_shell.html',
            content=content,
            sops_by_dept=sops_by_dept,
            active_file=filename,
            has_master_qms=has_master_qms,
            app_manual_file=APPLICATION_MANUAL_FILE
        )
    except Exception as e:
        return f"QMS Connectivity Error: {e}", 500


@public_bp.route('/trust-center', endpoint='trust_center')
def trust_center():
    """
    Public Institutional Trust Center (SOC 2 & ISO 9001 Showcase).
    Exposes verified public credentials, capabilities, and safety ratings
    without exposing internal operational procedures.
    """
    return render_template('trust_center.html')

@public_bp.route('/institutional', endpoint='institutional_redirect')
def institutional_redirect():
    """Canonical redirect from /institutional to the Institutional Trust Center (BUG-197 Track 8)."""
    return redirect(url_for('public.trust_center'), code=301)

@public_bp.route('/locations/<city>', endpoint='location_page')
def location_page(city):
    from core.services.seo_media_engine import SEOMediaEngine
    city_lower = city.lower().strip()
    if city_lower in LOCATIONS_DATA:
        raw_data = LOCATIONS_DATA[city_lower]
    elif re.match(r'^[a-z0-9\-]+$', city_lower):
        clean_name = city_lower.replace('-', ' ').title()
        raw_data = {
            'name': clean_name,
            'title': f'Commercial Cleaning & Janitorial Services in {clean_name} | HWB Cleaning',
            'h1': f'Commercial Cleaning & Janitorial Services in {clean_name}',
            'meta_desc': f'HWB Cleaning Services LLC provides OSHA-compliant commercial cleaning and janitorial services in {clean_name}, TX. Request a custom quote today.',
            'desc': f'Focus on business operations rather than cleaning issues. The team identifies gaps in current setups and provides reliable plans for facilities in {clean_name} and surrounding Texas corridors.'
        }
    else:
        abort(404)
    static_dir = current_app.static_folder
    data = SEOMediaEngine.enrich_location_media(city_lower, raw_data, static_dir)
    city_ops = CITY_LOCAL_OPERATIONS.get(city_lower)
    if city_ops:
        data['local_overview'] = city_ops['local_overview']
        data['local_challenges'] = city_ops['local_challenges']
        data['verified_primary_ref'] = VERIFIED_DFW_REFERENCES[city_ops['primary_ref_key']]
        data['verified_secondary_ref'] = VERIFIED_DFW_REFERENCES[city_ops['secondary_ref_key']]
        data['nearby_city_cards'] = [
            {
                'slug': nslug,
                'name': LOCATIONS_DATA[nslug]['name'],
                'county': LOCATIONS_DATA[nslug].get('county', 'North Texas'),
            }
            for nslug in city_ops.get('nearby_cities', [])
            if nslug in LOCATIONS_DATA
        ]
    else:
        data['verified_primary_ref'] = VERIFIED_DFW_REFERENCES['urban_bluff_dallas']
        data['verified_secondary_ref'] = VERIFIED_DFW_REFERENCES['ntx_dealz_arlington']
        data['nearby_city_cards'] = [
            {'slug': s, 'name': LOCATIONS_DATA[s]['name'], 'county': LOCATIONS_DATA[s].get('county', 'North Texas')}
            for s in ('dallas', 'plano', 'frisco', 'fort-worth', 'arlington')
        ]
    enriched_facilities = [
        SEOMediaEngine.enrich_facility_media(f, static_dir)
        for f in FACILITIES_DATA.values()
    ]
    return render_template('location.html', data=data, facilities_list=enriched_facilities)


QUOTE_FACILITY_CHIP_MAP = {
    'office': 'office',
    'corporate-offices': 'office',
    'executive-office': 'office',
    'daycare': 'daycare',
    'daycare-childcare': 'daycare',
    'schools-education': 'daycare',
    'school': 'daycare',
    'childcare': 'daycare',
    'medical': 'medical',
    'medical-dental': 'medical',
    'clinic': 'medical',
    'industrial': 'industrial',
    'warehouses-industrial': 'industrial',
    'warehouse': 'industrial',
    'worship': 'worship',
    'churches-nonprofits': 'worship',
    'church': 'worship',
    'construction': 'construction',
    'construction-subdivisions': 'construction',
    'post-construction': 'construction',
    'automotive': 'automotive',
    'auto-dealerships': 'automotive',
    'dealership': 'automotive',
    'other': 'other',
}


@public_bp.route('/facilities/<facility_slug>', endpoint='facility_page')
def facility_page(facility_slug: str):
    """Dedicated SEO & AI Search (GEO) Facility Hub with statutory citations and inline walkthrough capture."""
    from core.services.seo_media_engine import SEOMediaEngine
    slug_clean = (facility_slug or '').lower().strip()
    if slug_clean not in FACILITIES_DATA:
        abort(404)
    static_dir = current_app.static_folder
    data = SEOMediaEngine.enrich_facility_media(FACILITIES_DATA[slug_clean], static_dir)
    enriched_list = [
        SEOMediaEngine.enrich_facility_media(f, static_dir)
        for f in FACILITIES_DATA.values()
    ]
    prefill_city = (request.args.get('city') or '').strip()[:80]
    mapped_chip = 'schools-education' if slug_clean == 'schools-education' else QUOTE_FACILITY_CHIP_MAP.get(slug_clean, 'office')
    return render_template(
        'facility.html',
        data=data,
        facilities_list=enriched_list,
        locations_list=list(LOCATIONS_DATA.items()),
        prefill_city=prefill_city,
        mapped_facility_chip=mapped_chip,
    )


@public_bp.route('/get-quote', methods=['GET', 'POST'], endpoint='get_quote')
@rate_limit(limit=15, period_seconds=60, scope="public_quote")
def get_quote():
    """Enterprise client intake form with bot honey-pot filtering and data sanitization."""
    if request.method == 'POST':
        try:
            data = request.form
            form_version = data.get('form_version', 'v1')
            
            if form_version == "v2":
                sqf_v2_raw = re.sub(r'[^0-9.]', '', str(data.get('sqft', '') or ''))
                try:
                    sqf = float(sqf_v2_raw) if sqf_v2_raw else 0.0
                except ValueError:
                    sqf = 0.0
                need = 2
                facility_type = (data.get('facility_type') or 'Not Specified').strip()
                frequency = (data.get('frequency') or '').strip() or 'Standard Business (Pending Verification)'
                need_label = "Handshake Protocol"
                city = (data.get('city') or '').strip()
                zipcode = (data.get('zipcode') or '').strip()
                job_title = ""
                target_start = "Within 30 Days"
                scope_addons = []
            else:
                sqf_raw = re.sub(r'[^0-9.]', '', str(data.get('sqft', '') or ''))
                try:
                    sqf = float(sqf_raw) if sqf_raw else 0.0
                except ValueError:
                    sqf = 0.0
                try:
                    need = int(data.get('need', 2) or 2)
                except ValueError:
                    need = 2
                raw_fac_post = (data.get('facility_type') or 'office').strip()
                facility_type = QUOTE_FACILITY_CHIP_MAP.get(raw_fac_post.lower(), raw_fac_post)
                frequency = (data.get('frequency') or '').strip() or 'Standard'
                need_labels = { "1": "Slow Traffic", "2": "High Traffic", "3": "24/7 Production" }
                need_label = need_labels.get(data.get('need'), "Standard")
                city = (data.get('city') or '').strip()
                zipcode = (data.get('zipcode') or '').strip()
                job_title = (data.get('job_title') or '').strip()
                target_start = (data.get('target_start') or 'within_30').strip()
                scope_addons = request.form.getlist('scope_addons')
            
            multiplier = 1.0
            if need == 2: multiplier = 1.5
            if need == 3: multiplier = 2.5
            annual_value = (sqf * 0.12) * multiplier * 12 if sqf > 0 else 0.0
            
            company = (data.get('company') or '').strip()
            name = (data.get('name') or '').strip()
            email = (data.get('email') or '').strip()
            phone = (data.get('phone') or '').strip()
            
            # If Mobile Express or company omitted, generate descriptive title
            if not company:
                company = f"{name}'s Commercial Facility" if name else "Commercial Client Facility"
            if not city:
                city = "Pending Walkthrough / Discovery"
            if not frequency or frequency == 'Standard':
                frequency = "Standard Business (Pending Verification)"
            
            # Enterprise Bot Defense (HWB-QMS-11.10): Honeypot + Signed Speed Gate + Lexical Scan + Origin Check
            is_bot, bot_reason = evaluate_bot_defense(request)
            
            data_dict = {
                'lead_id': None,
                'reference_code': 'LEAD-#00000',
                'name': name,
                'company': company,
                'email': email,
                'phone': phone,
                'facility_type': facility_type,
                'sqft': f"{int(sqf):,}" if sqf > 0 else "Pending Walkthrough Verification",
                'need_label': need_label,
                'city': city,
                'zipcode': zipcode,
                'frequency': frequency
            }

            if is_bot:
                print(f"[BOT_DEFENSE_BLOCKED] Bot submission dropped via Silent Blackhole. Reason: {bot_reason} | IP: {request.remote_addr} | Target: {company} / {email}", flush=True)
                try:
                    from core.services.security_logger import log_security_event
                    log_security_event(
                        event_category='BOT_DEFENSE',
                        event_action='BOT_DROPPED',
                        severity='WARNING',
                        endpoint='/get-quote',
                        http_method='POST',
                        status_code=200,
                        details={'reason': bot_reason, 'target_company': company, 'target_email': email}
                    )
                except Exception:
                    pass
                return render_template('quote_success.html', data=data_dict)

            raw_phone = (data.get('phone') or '').strip()
            if raw_phone and not is_valid_nanp_phone(raw_phone):
                log_security_event(
                    event_category='BOT_DEFENSE',
                    event_action='BOT_DROPPED',
                    severity='WARNING',
                    endpoint='/get-quote',
                    http_method='POST',
                    status_code=200,
                    details={
                        'form_name': 'Client Quote Form',
                        'reason': f"Invalid US phone format rejected ('{raw_phone[:24]}')",
                        'target_company': company,
                        'target_email': email,
                    },
                )
                return render_template('quote_success.html', data=data_dict)
            clean_p = clean_phone(raw_phone) if raw_phone else ''
            clean_e = clean_email(data.get('email')) or (data.get('email') or '').strip()

            # BUG-194 Server-Side Contact Gate: Block blank headless link-crawler POST probes
            # (e.g. YouTube/Google/Outlook security scanners waiting >=3s and submitting empty forms).
            has_valid_email = bool(
                clean_e and '@' in clean_e and '.' in clean_e.split('@')[-1]
            )
            has_valid_phone = bool(
                clean_p and len(extract_phone_digits(clean_p)) == 10
            )
            if not has_valid_email and not has_valid_phone:
                try:
                    from core.services.security_logger import log_security_event
                    log_security_event(
                        event_category='BOT_DEFENSE',
                        event_action='BOT_DROPPED',
                        severity='WARNING',
                        endpoint='/get-quote',
                        http_method='POST',
                        status_code=200,
                        details={
                            'form_name': 'Client Quote Form',
                            'reason': 'Empty or invalid contact probe rejected (no valid email or 10-digit phone)',
                            'target_company': company,
                            'target_email': clean_e,
                        },
                    )
                except Exception:
                    pass
                return render_template('quote_success.html', data=data_dict)

            consent_val = data.get('tcpa_consent')
            if not clean_p:
                consent_str = "Not Applicable (Email Only Lead)"
            elif consent_val:
                consent_str = "Granted (Explicit Checkbox)"
            else:
                consent_str = "Not Provided (Phone On File, No SMS)"

            try:
                import hashlib
                from core.services.security_logger import log_security_event
                tcpa_disclosure_canonical = (
                    "If providing a phone number, I authorize HWB Cleaning Services LLC to send my proposal "
                    "and service updates by phone call or SMS text message to the number provided. "
                    "Consent is not a condition of purchase. Message and data rates may apply; reply STOP to opt out."
                )
                disclosure_hash = hashlib.sha256(tcpa_disclosure_canonical.encode("utf-8")).hexdigest()
                log_security_event(
                    event_category='CONSENT_LEDGER',
                    event_action='QUOTE_CONSENT_RECORDED',
                    severity='INFO',
                    endpoint='/get-quote',
                    http_method='POST',
                    status_code=200,
                    details={
                        'email': clean_e,
                        'phone_provided': bool(clean_p),
                        'tcpa_affirmative_opt_in': bool(consent_val),
                        'consent_status': consent_str,
                        'policy_version': 'TERMS-v2.4.0|PRIVACY-v2.5.0',
                        'disclosure_sha256': disclosure_hash,
                    }
                )
            except Exception:
                pass

            addons_str = ", ".join(scope_addons) if scope_addons else "None Specified"
            full_notes = (
                f"TCPA Consent: {consent_str} | "
                f"Horizon: {target_start} | "
                f"Frequency: {frequency} | "
                f"Scope Addons: {addons_str}"
            )
            
            db_url = current_app.config['DATABASE_URL']
            conn = get_db(db_url)
            is_repeat_lead = False
            try:
                with conn.cursor() as cur:
                    actual_source = 'Website Quote Form (Mobile Express)' if form_version == 'mobile_express' else f'Website Quote Form ({form_version})'
                    phone_digits = extract_phone_digits(clean_p)
                    existing_lead = None

                    if phone_digits and len(phone_digits) == 10:
                        cur.execute('''
                            SELECT id, sqf, estimated_annual_value, notes
                            FROM "Leads"
                            WHERE COALESCE(is_duplicate, FALSE) = FALSE
                              AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s
                            ORDER BY id ASC LIMIT 1;
                        ''', (phone_digits,))
                        existing_lead = cur.fetchone()

                    if not existing_lead and clean_e:
                        cur.execute('''
                            SELECT id, sqf, estimated_annual_value, notes
                            FROM "Leads"
                            WHERE COALESCE(is_duplicate, FALSE) = FALSE
                              AND LOWER(TRIM(COALESCE(email, ''))) = LOWER(%s)
                            ORDER BY id ASC LIMIT 1;
                        ''', (clean_e,))
                        existing_lead = cur.fetchone()

                    if not existing_lead and company and city and city != 'Pending Walkthrough / Discovery':
                        cur.execute('''
                            SELECT id, sqf, estimated_annual_value, notes
                            FROM "Leads"
                            WHERE COALESCE(is_duplicate, FALSE) = FALSE
                              AND LOWER(TRIM(COALESCE(center_name, ''))) = LOWER(TRIM(%s))
                              AND LOWER(TRIM(COALESCE(city, ''))) = LOWER(TRIM(%s))
                            ORDER BY id ASC LIMIT 1;
                        ''', (company, city))
                        existing_lead = cur.fetchone()

                    if existing_lead:
                        is_repeat_lead = True
                        lead_id = existing_lead[0]
                        prev_sqf = int(existing_lead[1] or 0)
                        prev_val = float(existing_lead[2] or 0.0)
                        prev_notes = existing_lead[3] or ''
                        merged_sqf = int(sqf) if int(sqf) > 0 else prev_sqf
                        merged_val = float(annual_value) if float(annual_value) > 0 else prev_val
                        stamp = datetime.now().strftime('%Y-%m-%d')
                        merged_notes = f"{prev_notes}\n[REPEAT REQUEST {stamp}]: {full_notes}".strip()

                        cur.execute('''
                            UPDATE "Leads"
                            SET center_name = COALESCE(NULLIF(%s, ''), center_name),
                                decision_maker = COALESCE(NULLIF(%s, ''), decision_maker),
                                email = COALESCE(NULLIF(%s, ''), email),
                                phone = COALESCE(NULLIF(%s, ''), phone),
                                facility_type = COALESCE(NULLIF(%s, ''), facility_type),
                                sqf = %s,
                                estimated_annual_value = %s,
                                traffic_cycle = COALESCE(NULLIF(%s, ''), traffic_cycle),
                                notes = %s,
                                city = CASE WHEN %s != 'Pending Walkthrough / Discovery' AND %s != '' THEN %s ELSE city END,
                                zipcode = COALESCE(NULLIF(%s, ''), zipcode),
                                job_title = COALESCE(NULLIF(%s, ''), job_title),
                                priority_level = 'High'
                            WHERE id = %s;
                        ''', (
                            company, name, clean_e, clean_p, facility_type,
                            merged_sqf, merged_val, frequency, merged_notes,
                            city, city, city, zipcode, job_title, lead_id
                        ))
                    else:
                        cur.execute('''
                            INSERT INTO "Leads" (
                                center_name, decision_maker, email, phone, facility_type, sqf,
                                estimated_annual_value, status, lead_source, traffic_cycle, notes,
                                city, zipcode, job_title
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            RETURNING id
                        ''', (
                            company, name, clean_e, clean_p, facility_type,
                            int(sqf), annual_value, 'New', actual_source,
                            frequency, full_notes, city, zipcode, job_title
                        ))
                        inserted_row = cur.fetchone()
                        lead_id = inserted_row[0] if inserted_row else None

                    ref_code = f"LEAD-#{int(lead_id or 0):05d}"
                    data_dict['lead_id'] = lead_id
                    data_dict['lead_update_token'] = generate_lead_update_token(int(lead_id)) if lead_id else ''
                    data_dict['already_registered'] = is_repeat_lead
                    data_dict['reference_code'] = ref_code
                    
                    request_type = "Quick Registration" if form_version == "v2" else "Full Cleaning Plan"
                    email_body = f"""
                    <div style="font-family: 'Inter', sans-serif; padding: 40px; border: 1px solid #e2e8f0; border-radius: 8px; max-width: 600px;">
                        <div style="display: flex; justify-content: space-between; border-bottom: 3px solid #2563eb; padding-bottom: 20px; margin-bottom: 30px;">
                            <div>
                                <div style="font-weight: 900; font-size: 18px; color: #2563eb;">HWB NOTIFICATION</div>
                                <div style="font-size: 10px; color: #64748b; text-transform: uppercase; letter-spacing: 0.1em; margin-top: 5px;">Request Type: {request_type} ({ref_code})</div>
                            </div>
                        </div>
                        <div style="line-height: 1.8; color: #1e293b; font-size: 14px;">
                            <h2 style="font-size: 18px; font-weight: 800; margin-bottom: 20px;">{'Updated Commercial Lead Request' if is_repeat_lead else 'New Commercial Lead Intake'}</h2>
                            <p><strong>Organization:</strong> {data.get('company')}</p>
                            <p><strong>Contact:</strong> {data.get('name')}{f" ({job_title})" if job_title else ""}</p>
                            <p><strong>Email Address:</strong> {clean_e}</p>
                            <p><strong>Phone Number:</strong> {clean_p or 'Not Provided (Email Only Request)'}</p>
                            <p><strong>Contact Permission:</strong> {consent_str}</p>
                            <p><strong>Location:</strong> {city or 'DFW Metroplex'}, TX {zipcode}</p>
                            <p><strong>Building Details:</strong> {facility_type} ({data_dict['sqft']} SQF) &bull; {frequency}</p>
                            <p><strong>Target Horizon:</strong> {target_start}</p>
                            <p><strong>Scope Additions:</strong> {addons_str}</p>
                            <p><strong>Estimated Annual Valuation:</strong> ${annual_value:,.2f}</p>
                            <hr style="border: none; border-top: 1px solid #f1f5f9; margin: 30px 0;">
                            <p style="font-size: 12px; color: #94a3b8; font-style: italic;">Automatic message from the HWB system.</p>
                        </div>
                    </div>
                    """
                    notification_payload = {
                        'lead_id': lead_id,
                        'reference_code': ref_code,
                        'is_repeat': is_repeat_lead,
                        'company': data.get('company'),
                        'name': data.get('name'),
                        'job_title': job_title,
                        'phone': clean_p,
                        'email': clean_e,
                        'city': city,
                        'zipcode': zipcode,
                        'facility_type': facility_type,
                        'sqft': data_dict.get('sqft', 'Pending Verification'),
                        'frequency': frequency,
                        'target_start': target_start,
                        'scope_addons': scope_addons,
                        'annual_value': annual_value,
                        'form_version': form_version
                    }
                    
                    if not is_repeat_lead:
                        cur.execute('''
                            INSERT INTO "PendingOutbox" (recipient, subject, body, status, created_at)
                            VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP)
                        ''', ('hdominguez@hwbcleaning.com, sales@hwbcleaning.com', f"ACTION REQUIRED: New Lead Ingested ({data.get('company')})", email_body, 'SENT'))
                    
                    cur.execute('''
                        INSERT INTO "SigmaInteractionLog" (user_prompt, agent_explanation, tools_used, status)
                        VALUES (%s, %s, %s, %s)
                    ''', (
                        'Lead Ingestion Webhook',
                        f"{'Updated existing' if is_repeat_lead else 'Captured'} {form_version} lead from {data.get('company')} ({ref_code})",
                        '["web_quote_form", "task_queue", "telegram", "graph_email"]',
                        'SUCCESS'
                    ))

                conn.commit()
            finally:
                conn.close()

            # Enqueue asynchronous real-time dispatch (Telegram + Graph Email)
            try:
                task_queue.enqueue(
                    dispatch_lead_notifications,
                    notification_payload,
                    name=f"lead_notify_{(data.get('company') or 'unnamed')[:24]}"
                )
            except Exception as queue_err:
                print(f"[PUBLIC_WARN] Async task enqueue error: {queue_err}", flush=True)
                try:
                    dispatch_lead_notifications(notification_payload)
                except Exception as sync_err:
                    print(f"[PUBLIC_ERROR] Sync notification fallback error: {sync_err}", flush=True)

            return render_template('quote_success.html', data=data_dict)
        except Exception as e:
            print(f"Quote Error: {e}")
            flash("Processing error. Please call (214)-586-0257.")
            
    raw_facility_arg = (
        request.args.get('facility') or request.args.get('type') or 'office'
    ).strip().lower()
    prefill_facility = QUOTE_FACILITY_CHIP_MAP.get(raw_facility_arg, 'office')
    prefill_city = (request.args.get('city') or '').strip()[:80]
    prefill_zip = (request.args.get('zip') or '').strip()[:10]
    return render_template(
        'quote_form.html',
        prefill_facility=prefill_facility,
        prefill_city=prefill_city,
        prefill_zip=prefill_zip,
    )

@public_bp.route('/update-quote-details', methods=['POST'], endpoint='update_quote_details')
@public_bp.route('/update-quote-sqft', methods=['POST'], endpoint='update_quote_sqft')
@rate_limit(limit=15, period_seconds=60, scope="public_quote_step2")
def update_quote_details():
    """Optional post-submission pricing calibration updater (Option B: Mobile Express Enrichment)."""
    lead_id = request.form.get('lead_id')
    lead_update_token = request.form.get('lead_update_token')
    sqft_val = (request.form.get('sqft') or '').strip().replace(',', '')
    city_val = (request.form.get('city') or '').strip()
    freq_val = (request.form.get('frequency') or '').strip()

    if lead_id and str(lead_id).isdigit():
        enforce_step2_token = (
            not current_app.config.get('TESTING')
            or bool(lead_update_token)
            or request.headers.get('X-Enforce-Bot-Defense') == '1'
        )
        if enforce_step2_token:
            tok_ok, tok_reason = validate_lead_update_token(lead_update_token, int(lead_id))
            if not tok_ok:
                log_security_event(
                    event_category='BOT_DEFENSE',
                    event_action='BOT_DROPPED',
                    severity='WARNING',
                    endpoint=request.path,
                    http_method='POST',
                    status_code=403,
                    details={'form_name': 'Quote Step-2 Box', 'reason': tok_reason, 'target_company': f'Lead #{lead_id}'},
                )
                return jsonify({'status': 'error', 'message': 'Session expired. Please submit a new quote request.'}), 403
        try:
            db_url = current_app.config['DATABASE_URL']
            conn = get_db(db_url)
            with conn.cursor() as cur:
                updates = []
                params = []
                notes_append = []

                if sqft_val:
                    try:
                        sqf = float(sqft_val)
                        annual_value = (sqf * 0.12) * 1.5 * 12
                        updates.append("sqf = %s")
                        params.append(int(sqf))
                        updates.append("estimated_annual_value = %s")
                        params.append(annual_value)
                        notes_append.append(f"Building Size Added: {int(sqf):,} SF")
                    except ValueError:
                        pass

                if city_val:
                    updates.append("city = %s")
                    params.append(city_val)
                    notes_append.append(f"City Confirmed: {city_val}")

                if freq_val:
                    updates.append("traffic_cycle = %s")
                    params.append(freq_val)
                    notes_append.append(f"Frequency Selected: {freq_val}")

                if notes_append:
                    updates.append("notes = COALESCE(notes, '') || %s")
                    params.append(" | " + " | ".join(notes_append))

                if updates:
                    params.append(int(lead_id))
                    sql = f'UPDATE "Leads" SET {", ".join(updates)} WHERE id = %s'
                    cur.execute(sql, tuple(params))
                    conn.commit()
                    print(f"[PUBLIC_SUCCESS] Quote details enriched for Lead #{lead_id}: {notes_append}", flush=True)

            conn.close()
        except Exception as e:
            print(f"[PUBLIC_WARN] Quote details update error: {e}", flush=True)

    return jsonify({
        'status': 'success',
        'lead_id': lead_id,
        'sqft': sqft_val,
        'city': city_val,
        'frequency': freq_val
    })


@public_bp.route('/robots.txt', endpoint='robots_txt')
def robots_txt():
    host = request.host.lower()
    if 'hwbcleaning.com' not in host:
        return "User-agent: *\nDisallow: /\n", 200, {'Content-Type': 'text/plain'}
    return send_from_directory(current_app.static_folder, 'robots.txt')

@public_bp.after_request
def protect_staging_indexing(response):
    host = request.host.lower()
    if 'hwbcleaning.com' not in host:
        response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    else:
        response.headers['X-Robots-Tag'] = (
            'index, follow, max-image-preview:large, max-snippet:-1, max-video-preview:-1'
        )
    # RFC 8288 HTTP Link headers for AI Search & Canonical Discovery (200 OK only — BUG-203)
    if response.status_code == 200:
        canon_url = f"https://www.hwbcleaning.com{request.path}"
        response.headers['Link'] = (
            f'<{canon_url}>; rel="canonical", '
            '<https://www.hwbcleaning.com/llms.txt>; rel="alternate"; type="text/plain"; title="AI Knowledge Summary", '
            '<https://www.hwbcleaning.com/llms-full.txt>; rel="alternate"; type="text/plain"; title="AI Full Knowledge Corpus"'
        )
    return response

@public_bp.route('/sitemap.xml', endpoint='sitemap_xml')
def sitemap_xml():
    from flask import Response
    from core.services.seo_media_engine import SEOMediaEngine
    xml_body = SEOMediaEngine.generate_dynamic_sitemap_xml(
        FACILITIES_DATA, LOCATIONS_DATA
    )
    return Response(xml_body, mimetype='application/xml; charset=utf-8')

@public_bp.route('/llms.txt', endpoint='llms_txt')
@public_bp.route('/.well-known/llms.txt')
@public_bp.route('/ai.txt')
def llms_txt():
    resp = send_from_directory(current_app.static_folder, 'llms.txt')
    resp.headers['Content-Type'] = 'text/plain; charset=utf-8'
    return resp

@public_bp.route('/llms-full.txt', endpoint='llms_full_txt')
def llms_full_txt():
    resp = send_from_directory(current_app.static_folder, 'llms-full.txt')
    resp.headers['Content-Type'] = 'text/plain; charset=utf-8'
    return resp

@public_bp.route('/hwb8f4e2a9c1b7d3e5f6a0b2c4d8e1f3.txt', endpoint='indexnow_key_txt')
def indexnow_key_txt():
    resp = send_from_directory(current_app.static_folder, 'hwb8f4e2a9c1b7d3e5f6a0b2c4d8e1f3.txt')
    resp.headers['Content-Type'] = 'text/plain; charset=utf-8'
    return resp

@public_bp.route('/favicon.ico', endpoint='favicon')
def favicon():
    return send_from_directory(current_app.static_folder, 'favicon.ico')

@public_bp.route('/work-with-us', methods=['GET'], endpoint='work_with_us')
def work_with_us():
    """Public portal for cleaning technician applications and subcontractor intake."""
    job_positions = []
    try:
        from core.services.database import get_db
        conn = get_db(current_app.config['DATABASE_URL'])
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "JobPositions" WHERE is_active = TRUE ORDER BY id ASC;')
            job_positions = [dict(r) for r in cur.fetchall()]
        conn.close()
    except Exception as e:
        print(f"[WORK-WITH-US] Error loading job positions: {e}", flush=True)
    return render_template('work_with_us.html', job_positions=job_positions)

@public_bp.route('/careers', methods=['GET'], endpoint='careers')
def careers():
    """SEO alias 301 redirect to work-with-us."""
    return redirect(url_for('public.work_with_us'), code=301)

@public_bp.route('/onboard/bosanna', methods=['GET'], endpoint='bosanna_onboarding')
@public_bp.route('/portal/bosanna/onboard', methods=['GET'], endpoint='bosanna_onboarding_portal')
def bosanna_onboarding():
    """White-labeled Bosanna LLC workforce compliance and technician onboarding portal (Model C)."""
    return render_template('bosanna_onboarding.html')


def _mask_partner_email_hint(raw_email: str) -> str:
    """Returns a privacy-masked email hint (e.g., 'j***g@gmail.com') for the expired-link lock screen."""
    e = str(raw_email or '').strip()
    if '@' not in e:
        return 'your registered email inbox'
    local, domain = e.split('@', 1)
    if len(local) <= 2:
        masked_local = f"{local[:1]}***"
    else:
        masked_local = f"{local[0]}***{local[-1]}"
    return f"{masked_local}@{domain}"


def _is_onboarding_token_expired(partner_row: dict) -> bool:
    """
    Enforces the Fortune 500 Dual-Stage Onboarding Link Expiration Policy (SEC-004 / SEC-005 / BUG-177):
    0. Inactive / Terminated Lock: Any employee marked Terminated, Fired, or Suspended (or Revoked badge)
       is treated as immediately expired.
    1. Unopened Invite Window (7 Days): If onboarding_first_opened_at IS NULL and the link has not
       been signed (msa_signed or onboarding_packet_signed), an unopened invitation expires 7 days
       after onboarding_invited_at.
    2. Explicit / Active Window (14 Days after first open, or explicit onboarding_token_expires_at):
       Any link whose onboarding_token_expires_at is in the past is expired.
    """
    from datetime import datetime as dt_cls, timedelta, timezone

    emp_status = str(partner_row.get('employment_status') or '').strip()
    badge_st = str(partner_row.get('badge_status') or '').strip()
    if emp_status in ('Terminated', 'Fired', 'Suspended') or badge_st == 'Revoked':
        return True

    # 1. Check 7-day unopened invitation TTL if never opened and not yet signed
    is_signed = bool(partner_row.get('msa_signed') or partner_row.get('onboarding_packet_signed'))
    if not partner_row.get('onboarding_first_opened_at') and not is_signed:
        inv_val = partner_row.get('onboarding_invited_at')
        if inv_val:
            if isinstance(inv_val, str):
                try:
                    inv_val = dt_cls.fromisoformat(inv_val.replace('Z', '+00:00'))
                except Exception:
                    inv_val = None
            if inv_val is not None:
                now_inv = dt_cls.now(timezone.utc) if getattr(inv_val, 'tzinfo', None) else dt_cls.now()
                if (inv_val + timedelta(days=7)) < now_inv:
                    return True

    # 2. Check explicit onboarding_token_expires_at timestamp
    exp_val = partner_row.get('onboarding_token_expires_at')
    if not exp_val:
        return False
    if isinstance(exp_val, str):
        try:
            exp_val = dt_cls.fromisoformat(exp_val.replace('Z', '+00:00'))
        except Exception:
            return False
    now_ref = dt_cls.now(timezone.utc) if getattr(exp_val, 'tzinfo', None) else dt_cls.now()
    return exp_val < now_ref


@public_bp.route('/onboard/subcontractor/<token>', methods=['GET'], endpoint='subcontractor_onboarding')
def subcontractor_onboarding(token: str):
    """Pre-filled 1099 Subcontractor Partner Self-Service Onboarding Portal (HWB-QMS-7.6 / BUG-139 / SEC-002 / SEC-004)."""
    import hashlib
    from core.services.database import get_db
    from core.services.security_logger import log_security_event
    from database.schema_engine import ensure_subcontractor_onboarding_schema
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        ensure_subcontractor_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "SubcontractorPartners" WHERE onboarding_token = %s LIMIT 1;', (token,))
            row = cur.fetchone()
            if not row:
                return render_template('404.html'), 404
            partner = dict(row)
            sub_id = partner['id']
            ref_code = f"SUB-#{int(sub_id):04d}"
            token_expired = _is_onboarding_token_expired(partner)

            # Stamp onboarding_first_opened_at on first valid visit and set 14-day active compliance window
            if not token_expired and not partner.get('onboarding_first_opened_at'):
                try:
                    cur.execute(
                        '''
                        UPDATE "SubcontractorPartners"
                        SET onboarding_first_opened_at = CURRENT_TIMESTAMP,
                            onboarding_token_expires_at = CURRENT_TIMESTAMP + INTERVAL '14 days'
                        WHERE id = %s;
                        ''',
                        (sub_id,),
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()

            submitted = (
                bool(request.args.get('submitted'))
                or bool(partner.get('msa_signed'))
                or bool(partner.get('onboarding_completed_at'))
            )

            # SEC-004 Zero-Data Lock Screen on Expired Links:
            # Never pass pre-filled PII, address, phone, email, or TIN to Jinja2 when a link is expired.
            if token_expired:
                masked_email = _mask_partner_email_hint(partner.get('email') or '')
                partner = {
                    'id': sub_id,
                    'company_name': partner.get('company_name') or 'Registered Trade Partner',
                    'masked_email': masked_email,
                    'onboarding_token': token,
                }
                submitted = False

            try:
                log_security_event(
                    event_category='DATA_LIFECYCLE',
                    event_action='SUBCONTRACTOR_EXPIRED_PORTAL_LOCKED' if token_expired else 'SUBCONTRACTOR_PORTAL_VIEWED',
                    severity='WARNING' if token_expired else 'INFO',
                    endpoint='/onboard/subcontractor/[REDACTED_TOKEN]',
                    details={
                        'subcontractor_id': sub_id,
                        'reference_code': ref_code,
                        'token_sha256_prefix': hashlib.sha256(token.encode('utf-8')).hexdigest()[:16],
                        'submitted': submitted,
                        'token_expired': token_expired,
                        'pii_scrubbed': bool(token_expired),
                    },
                )
            except Exception:
                pass
            return render_template(
                'subcontractor_onboarding.html',
                partner=partner,
                ref_code=ref_code,
                submitted=submitted,
                token_expired=token_expired,
            )
    finally:
        if conn:
            conn.close()


@public_bp.route('/onboard/subcontractor/<token>/renew-link', methods=['POST'], endpoint='subcontractor_onboarding_renew')
def subcontractor_onboarding_renew(token: str):
    """
    Renews an onboarding magic link (SEC-002 / SEC-004):
    - Protected by sliding-window rate limiting per token and client IP.
    - When a token has expired (or rotation is requested), rotates onboarding_token to a fresh
      cryptographic token (secrets.token_urlsafe(24)), resets onboarding_first_opened_at = NULL
      with a fresh 7-day unopened invite window, and delivers the new link exclusively to the
      subcontractor's registered email inbox.
    """
    import hashlib
    import secrets
    from core.services.database import get_db
    from core.services.security_logger import extract_client_ip, log_security_event
    from core.services.subcontractor_doc_extractor import check_extraction_rate_limit
    from database.schema_engine import ensure_subcontractor_onboarding_schema

    client_ip = extract_client_ip()
    allowed, _ = check_extraction_rate_limit(f"renew:{token}:{client_ip}", limit=5, window_seconds=600)
    if not allowed:
        return jsonify({
            'status': 'error',
            'code': 'RATE_LIMIT_EXCEEDED',
            'message': 'Too many link renewal attempts. Please wait 10 minutes and try again.',
        }), 429

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        ensure_subcontractor_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "SubcontractorPartners" WHERE onboarding_token = %s LIMIT 1;', (token,))
            row = cur.fetchone()
            if not row:
                return jsonify({'status': 'error', 'message': 'Invalid onboarding link.'}), 404
            partner = dict(row)
            sub_id = partner['id']
            was_expired = _is_onboarding_token_expired(partner)
            force_rotate = str(request.args.get('rotate') or request.form.get('rotate') or '').lower() in ('1', 'true', 'yes')
            should_rotate = bool(was_expired or force_rotate)
            active_token = f"sub_{sub_id}_{secrets.token_urlsafe(24)}" if should_rotate else token

            if should_rotate:
                cur.execute(
                    '''
                    UPDATE "SubcontractorPartners"
                    SET onboarding_token = %s,
                        onboarding_first_opened_at = NULL,
                        onboarding_invited_at = CURRENT_TIMESTAMP,
                        onboarding_token_expires_at = CURRENT_TIMESTAMP + INTERVAL '7 days',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                    ''',
                    (active_token, sub_id),
                )
            else:
                cur.execute(
                    '''
                    UPDATE "SubcontractorPartners"
                    SET onboarding_token = %s,
                        onboarding_token_expires_at = CURRENT_TIMESTAMP + INTERVAL '14 days',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                    ''',
                    (active_token, sub_id),
                )
            conn.commit()
            onboarding_url = f"{request.host_url.rstrip('/')}/onboard/subcontractor/{active_token}"
            email_sent = False
            if partner.get('email') and not current_app.config.get('TESTING'):
                try:
                    from core.services.notification_service import send_subcontractor_onboarding_invite_email
                    email_sent, _ = send_subcontractor_onboarding_invite_email({
                        'partner_id': sub_id,
                        'company_name': partner.get('company_name'),
                        'contact_name': partner.get('contact_name'),
                        'email': partner.get('email'),
                        'onboarding_url': onboarding_url,
                        'review_mode': 'Security Link Rotation & Renewal' if should_rotate else '14-Day Link Renewal',
                    })
                except Exception:
                    pass
            try:
                log_security_event(
                    event_category='DATA_LIFECYCLE',
                    event_action='SUBCONTRACTOR_LINK_RENEWED',
                    severity='INFO',
                    endpoint='/onboard/subcontractor/[REDACTED_TOKEN]/renew-link',
                    details={
                        'subcontractor_id': sub_id,
                        'was_expired': was_expired,
                        'token_rotated': should_rotate,
                        'email_sent': email_sent,
                        'old_token_sha256_prefix': hashlib.sha256(token.encode('utf-8')).hexdigest()[:16],
                    },
                )
            except Exception:
                pass
            masked_email = _mask_partner_email_hint(partner.get('email') or '')
            if should_rotate:
                return jsonify({
                    'status': 'success',
                    'token_rotated': True,
                    'email_sent': email_sent,
                    'masked_email': masked_email,
                    'message': f'For your security, a fresh onboarding link has been sent to {masked_email}.',
                })
            return jsonify({
                'status': 'success',
                'token_rotated': False,
                'email_sent': email_sent,
                'message': 'Your onboarding link has been renewed for 14 days.',
            })
    finally:
        if conn:
            conn.close()


@public_bp.route('/onboard/subcontractor/<token>/download/<doc_type>', methods=['GET'], endpoint='subcontractor_onboarding_download_doc')
def subcontractor_onboarding_download_doc(token: str, doc_type: str):
    """
    Token-authenticated self-service download of a subcontractor's recorded compliance documents
    (Signed MSA & TX DWC-83 PDF, Masked IRS Substitute Form W-9 Receipt PDF, or Uploaded COI PDF)
    from the Encrypted PostgreSQL Document Vault ("SubcontractorDocuments") (SEC-002).
    """
    import hashlib
    import io
    from flask import send_file
    from flask_login import current_user
    from core.services.database import get_db
    from core.services.security_logger import extract_client_ip, log_security_event
    from database.schema_engine import ensure_subcontractor_onboarding_schema
    from core.services.subcontractor_doc_extractor import (
        check_extraction_rate_limit,
        generate_signed_substitute_w9_pdf,
        retrieve_subcontractor_document_vault,
    )

    client_ip = extract_client_ip()
    allowed, _ = check_extraction_rate_limit(f"dl:{token}:{client_ip}", limit=20, window_seconds=600)
    if not allowed:
        return jsonify({
            'status': 'error',
            'code': 'RATE_LIMIT_EXCEEDED',
            'message': 'Too many document download requests. Please wait a few minutes and try again.',
        }), 429

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        ensure_subcontractor_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "SubcontractorPartners" WHERE onboarding_token = %s LIMIT 1;', (token.strip(),))
            row = cur.fetchone()
            if not row:
                return jsonify({'status': 'error', 'message': 'Invalid onboarding link.'}), 404
            sub = dict(row)
            if _is_onboarding_token_expired(sub):
                return jsonify({
                    'status': 'error',
                    'code': 'TOKEN_EXPIRED',
                    'message': 'This 30-day onboarding link has expired. Please request a fresh link to download recorded documents.',
                }), 410

            sub_id = sub['id']
            dt_low = (doc_type or '').strip().lower()
            if dt_low == 'w9':
                file_key = sub.get('w9_file_url')
                dl_tag = 'W9'
            elif dt_low in ('msa', 'dwc83', 'dwc'):
                file_key = sub.get('msa_file_url') or sub.get('dwc83_file_url')
                dl_tag = 'MSA_DWC83'
                dt_low = 'msa'
            elif dt_low == 'coi':
                file_key = sub.get('coi_file_url')
                dl_tag = 'COI'
            else:
                return jsonify({'status': 'error', 'message': 'Unsupported document type.'}), 400

            safe_co = re.sub(r'[^A-Za-z0-9_-]+', '_', str(sub.get('company_name') or f'SUB_{sub_id}')).strip('_')

            # SEC-002 Protection: On unauthenticated self-service W-9 downloads, always serve a TIN-masked
            # Substitute Form W-9 PDF (**-***1234 / ***-**-1234) so raw 9-digit SSN/EIN scans are never exposed
            # over a magic link. Authenticated backoffice admins use /api/v1/workforce/subcontractors/<id>/download/w9.
            is_admin_session = bool(getattr(current_user, 'is_authenticated', False))
            if dt_low == 'w9' and not is_admin_session and (file_key or sub.get('w9_ein_last4') or sub.get('ein_or_ssn')):
                masked_partner = dict(sub)
                raw_ein_col = str(sub.get('ein_or_ssn') or '')
                last4_col = str(sub.get('w9_ein_last4') or '')
                if '*' not in raw_ein_col:
                    digits_only = re.sub(r'\D', '', raw_ein_col)
                    last4_val = last4_col or (digits_only[-4:] if len(digits_only) >= 4 else 'XXXX')
                    is_ssn_mode = 'individual' in str(sub.get('tax_classification') or '').lower() or raw_ein_col.startswith('***-')
                    masked_partner['ein_or_ssn'] = f"***-**-{last4_val}" if is_ssn_mode else f"**-***{last4_val}"
                signed_dt_str = (
                    sub['msa_signed_at'].strftime('%m/%d/%Y %I:%M %p CST')
                    if sub.get('msa_signed_at') and hasattr(sub.get('msa_signed_at'), 'strftime')
                    else str(sub.get('msa_signed_at') or 'Recorded On File')
                )
                masked_w9_bytes = generate_signed_substitute_w9_pdf(
                    masked_partner,
                    sub.get('msa_signer_name') or sub.get('contact_name') or sub.get('company_name') or 'Authorized Signer',
                    sub.get('msa_signer_title') or 'Owner / Authorized Principal',
                    sub.get('msa_signer_ip') or '127.0.0.1',
                    signed_dt_str,
                    signature_hash=sub.get('msa_signature_hash') or '',
                )
                w9_sha = hashlib.sha256(masked_w9_bytes).hexdigest()
                log_security_event(
                    event_category='DATA_LIFECYCLE',
                    event_action='SUBCONTRACTOR_PORTAL_DOC_DOWNLOAD',
                    severity='INFO',
                    endpoint=f'/onboard/subcontractor/[REDACTED_TOKEN]/download/{dt_low}',
                    details={
                        'subcontractor_id': sub_id,
                        'company_name': sub.get('company_name'),
                        'doc_type': 'w9_masked_substitute',
                        'file_key': file_key,
                    },
                )
                resp = send_file(
                    io.BytesIO(masked_w9_bytes),
                    mimetype='application/pdf',
                    as_attachment=True,
                    download_name=f"{safe_co}_W9_Masked_Receipt.pdf",
                )
                resp.headers['X-Sigma-Vault-SHA256'] = w9_sha
                resp.headers['X-Sigma-Vault-Verified'] = 'true'
                resp.headers['X-Sigma-Vault-Version'] = '1'
                resp.headers['X-Sigma-TIN-Redacted'] = 'true'
                return resp

            vault_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'vault', 'hr_documents'))
            vault_doc = retrieve_subcontractor_document_vault(
                conn=conn,
                subcontractor_id=sub_id,
                doc_type=dt_low,
                file_key=file_key,
                vault_dir=vault_dir,
            )

            log_security_event(
                event_category='DATA_LIFECYCLE',
                event_action='SUBCONTRACTOR_PORTAL_DOC_DOWNLOAD',
                severity='INFO',
                endpoint=f'/onboard/subcontractor/[REDACTED_TOKEN]/download/{dt_low}',
                details={
                    'subcontractor_id': sub_id,
                    'company_name': sub.get('company_name'),
                    'doc_type': dt_low,
                    'file_key': file_key,
                },
            )

            safe_co = re.sub(r'[^A-Za-z0-9_-]+', '_', str(sub.get('company_name') or f'SUB_{sub_id}')).strip('_')
            if vault_doc and vault_doc.get('bytes'):
                ext = os.path.splitext(vault_doc.get('file_key') or file_key or '.pdf')[1] or '.pdf'
                dl_name = f"{safe_co}_{dl_tag}_v{vault_doc.get('version_number', 1)}{ext}"
                resp = send_file(
                    io.BytesIO(vault_doc['bytes']),
                    mimetype=vault_doc.get('mime_type') or 'application/pdf',
                    as_attachment=True,
                    download_name=dl_name,
                )
                resp.headers['X-Sigma-Vault-SHA256'] = vault_doc.get('sha256_checksum') or ''
                resp.headers['X-Sigma-Vault-Verified'] = 'true' if vault_doc.get('checksum_verified') else 'false'
                resp.headers['X-Sigma-Vault-Version'] = str(vault_doc.get('version_number', 1))
                return resp

            if file_key:
                disk_path = os.path.join(vault_dir, file_key)
                if os.path.exists(disk_path):
                    ext = os.path.splitext(file_key)[1] or '.pdf'
                    return send_file(
                        disk_path,
                        as_attachment=True,
                        download_name=f"{safe_co}_{dl_tag}{ext}",
                    )

            return jsonify({'status': 'error', 'message': f'No recorded {dl_tag} document found on file yet.'}), 404
    finally:
        if conn:
            conn.close()


@public_bp.route('/onboard/subcontractor/<token>/extract-document', methods=['POST'], endpoint='subcontractor_onboarding_extract')
def subcontractor_onboarding_extract(token: str):
    """
    Uploads and auto-extracts IRS Form W-9 or ACORD 25 COI fields in real time
    for the pre-filled 1099 onboarding portal, protected by per-IP/token rate limiting
    and AES-256 Fernet full-TIN encryption.
    """
    import json
    from datetime import datetime as dt_cls
    from werkzeug.utils import secure_filename
    from core.services.database import get_db
    from core.services.security_logger import extract_client_ip
    from database.schema_engine import ensure_subcontractor_onboarding_schema
    from core.services.subcontractor_doc_extractor import (
        extract_subcontractor_document_metadata,
        check_extraction_rate_limit,
        encrypt_and_mask_subcontractor_tin,
        deposit_subcontractor_document_vault,
    )

    client_ip = extract_client_ip()
    allowed, remaining_quota = check_extraction_rate_limit(f"{token}:{client_ip}", limit=15, window_seconds=600)
    if not allowed:
        return jsonify({
            'status': 'error',
            'code': 'RATE_LIMIT_EXCEEDED',
            'message': 'Too many document extraction requests. Please wait a few minutes and try again.',
        }), 429

    if 'file' not in request.files:
        return jsonify({'status': 'error', 'message': 'No document file uploaded.'}), 400
    f_obj = request.files['file']
    if not f_obj or not f_obj.filename:
        return jsonify({'status': 'error', 'message': 'Empty file selected.'}), 400

    doc_type = (request.form.get('doc_type') or 'w9').strip().lower()
    raw_bytes = f_obj.read()
    if not raw_bytes:
        return jsonify({'status': 'error', 'message': 'Uploaded file is empty.'}), 400

    from core.security import inspect_and_sanitize_file_upload
    airlock = inspect_and_sanitize_file_upload(f_obj.filename, raw_bytes)
    if not airlock.get('allowed'):
        return jsonify({
            'status': 'error',
            'code': 'SEC11_FILE_AIRLOCK_REJECTED',
            'message': f"Security check blocked file upload: {airlock.get('rejection_reason')}",
        }), 400

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        ensure_subcontractor_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "SubcontractorPartners" WHERE onboarding_token = %s LIMIT 1;', (token,))
            row = cur.fetchone()
            if not row:
                return jsonify({'status': 'error', 'message': 'Invalid onboarding link.'}), 404
            partner = dict(row)
            if _is_onboarding_token_expired(partner):
                return jsonify({
                    'status': 'error',
                    'code': 'TOKEN_EXPIRED',
                    'message': 'This onboarding link has expired after 30 days. Click Renew Link to continue.',
                }), 410
            sub_id = partner['id']

            vault_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'vault', 'hr_documents'))
            os.makedirs(vault_dir, exist_ok=True)
            clean_fn = secure_filename(f_obj.filename)
            tag = 'W9' if 'w9' in doc_type else 'COI'
            safe_name = f"sub_{sub_id}_{tag}_{int(dt_cls.now().timestamp())}_{clean_fn}"

            extracted = extract_subcontractor_document_metadata(
                raw_bytes, clean_fn, doc_type=doc_type, partner_row=partner
            )

            # SEC-003 Commercial Business EIN-Only Policy (No Personal SSNs Stored):
            # If an uploaded W-9 PDF contains a personal Social Security Number (XXX-XX-XXXX / tax_id_mode == 'ssn'),
            # we strip the SSN and do NOT store the SSN-bearing W-9 PDF bytes in PostgreSQL.
            import re as _re_tin
            raw_extracted_tin = str(extracted.get('ein_or_ssn') or '').strip()
            is_extracted_ssn = (
                tag == 'W9'
                and (
                    str(extracted.get('tax_id_mode') or '').lower() == 'ssn'
                    or bool(_re_tin.match(r'^(\*{3}|\d{3})-(\*{2}|\d{2})-\d{4}$', raw_extracted_tin))
                )
            )
            from core.security import compute_tax_id_hmac
            extracted_ein_hmac = (
                compute_tax_id_hmac(raw_extracted_tin)
                if (tag == 'W9' and not is_extracted_ssn)
                else None
            )
            if extracted_ein_hmac:
                cur.execute(
                    'SELECT id, company_name FROM "SubcontractorPartners" '
                    'WHERE ein_hmac = %s AND id <> %s LIMIT 1;',
                    (extracted_ein_hmac, sub_id),
                )
                dup_sub = cur.fetchone()
                if dup_sub:
                    return jsonify({
                        'status': 'error',
                        'code': 'DUPLICATE_EIN_DETECTED',
                        'message': (
                            'This 9-digit Federal Business EIN is already registered to an existing '
                            'subcontractor account. Please use your existing partner link or contact '
                            'HWB Operations at (214) 586-0257.'
                        ),
                    }), 409

            vault_receipt = None
            if not is_extracted_ssn:
                vault_receipt = deposit_subcontractor_document_vault(
                    conn=conn,
                    subcontractor_id=sub_id,
                    doc_type='w9' if tag == 'W9' else 'coi',
                    file_key=safe_name,
                    original_filename=clean_fn,
                    raw_bytes=raw_bytes,
                    mime_type=f_obj.mimetype or 'application/pdf',
                    uploaded_by='subcontractor_portal_extract',
                    uploaded_ip=client_ip,
                    vault_dir=vault_dir,
                )

            if tag == 'W9':
                if is_extracted_ssn:
                    extracted['ein_or_ssn'] = ''
                    extracted['ein_masked'] = ''
                    extracted['ein_last4'] = ''
                    extracted['tax_id_mode'] = 'ein'
                    extracted['ssn_rejected_policy'] = True
                    extracted['ssn_rejected_message'] = (
                        'Commercial Privacy Policy: For your privacy protection, HWB Cleaning does not collect or store '
                        'personal Social Security Numbers (SSN). Your business name and address were auto-filled — please '
                        'enter a 9-digit Business EIN (XX-XXXXXXX) below (or get a free IRS EIN in 2 minutes at irs.gov/ein).'
                    )
                    try:
                        from core.services.security_logger import log_security_event
                        log_security_event(
                            event_category='DATA_LIFECYCLE',
                            event_action='SUBCONTRACTOR_W9_SSN_REJECTED_BY_POLICY',
                            severity='INFO',
                            endpoint='/onboard/subcontractor/[REDACTED_TOKEN]/extract-document',
                            details={
                                'subcontractor_id': sub_id,
                                'policy': 'SEC-003 Commercial EIN-Only',
                                'ssn_persisted': False,
                            },
                        )
                    except Exception:
                        pass
                    cur.execute(
                        '''
                        UPDATE "SubcontractorPartners"
                        SET legal_entity_name = COALESCE(NULLIF(%s, ''), legal_entity_name),
                            tax_classification = COALESCE(NULLIF(%s, ''), tax_classification),
                            street_address = COALESCE(NULLIF(%s, ''), street_address),
                            city = COALESCE(NULLIF(%s, ''), city),
                            state = COALESCE(NULLIF(%s, ''), state),
                            zip_code = COALESCE(NULLIF(%s, ''), zip_code),
                            w9_extracted_json = %s,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s;
                        ''',
                        (
                            extracted.get('legal_entity_name') or '',
                            extracted.get('tax_classification') or '',
                            extracted.get('street_address') or '',
                            extracted.get('city') or '',
                            extracted.get('state') or '',
                            extracted.get('zip_code') or '',
                            json.dumps(extracted),
                            sub_id,
                        ),
                    )
                else:
                    raw_tin = extracted.get('ein_or_ssn') or ''
                    masked_tin, last4, encrypted_tin = encrypt_and_mask_subcontractor_tin(raw_tin, tax_id_mode='ein')
                    cur.execute(
                        '''
                        UPDATE "SubcontractorPartners"
                        SET w9_file_url = %s,
                            w9_status = 'File Uploaded (Review)',
                            legal_entity_name = COALESCE(NULLIF(%s, ''), legal_entity_name),
                            tax_classification = COALESCE(NULLIF(%s, ''), tax_classification),
                            street_address = COALESCE(NULLIF(%s, ''), street_address),
                            city = COALESCE(NULLIF(%s, ''), city),
                            state = COALESCE(NULLIF(%s, ''), state),
                            zip_code = COALESCE(NULLIF(%s, ''), zip_code),
                            ein_or_ssn = COALESCE(NULLIF(%s, ''), ein_or_ssn),
                            w9_ein_last4 = COALESCE(NULLIF(%s, ''), w9_ein_last4),
                            w9_tin_encrypted = COALESCE(%s, w9_tin_encrypted),
                            ein_hmac = COALESCE(%s, ein_hmac),
                            w9_extracted_json = %s,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s;
                        ''',
                        (
                            safe_name,
                            extracted.get('legal_entity_name') or '',
                            extracted.get('tax_classification') or '',
                            extracted.get('street_address') or '',
                            extracted.get('city') or '',
                            extracted.get('state') or '',
                            extracted.get('zip_code') or '',
                            masked_tin or raw_tin,
                            last4,
                            encrypted_tin,
                            extracted_ein_hmac,
                            json.dumps({**extracted, 'ein_or_ssn': masked_tin or raw_tin}),
                            sub_id,
                        ),
                    )
            else:
                exp_val = extracted.get('coi_expiration_date') or None
                already_signed = bool(partner.get('msa_signed'))
                next_onb_status = 'Docs Under Review' if already_signed else (partner.get('onboarding_status') or 'Docs In Progress')
                next_partner_status = 'Docs Submitted' if already_signed else (partner.get('status') or 'Pending Review')
                cur.execute(
                    '''
                    UPDATE "SubcontractorPartners"
                    SET coi_file_url = %s,
                        coi_status = 'File Uploaded (Review)',
                        coi_carrier = COALESCE(NULLIF(%s, ''), coi_carrier),
                        coi_policy_number = COALESCE(NULLIF(%s, ''), coi_policy_number),
                        coi_coverage_amount = COALESCE(NULLIF(%s, ''), coi_coverage_amount),
                        coi_expiration_date = COALESCE(%s::date, coi_expiration_date),
                        coi_extracted_json = %s,
                        onboarding_status = %s,
                        status = %s,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                    ''',
                    (
                        safe_name,
                        extracted.get('coi_carrier') or '',
                        extracted.get('coi_policy_number') or '',
                        extracted.get('coi_coverage_amount') or '',
                        exp_val if exp_val else None,
                        json.dumps(extracted),
                        next_onb_status,
                        next_partner_status,
                        sub_id,
                    ),
                )
                if already_signed:
                    cur.execute(
                        '''
                        INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, timestamp)
                        VALUES (%s, 'Subcontractor', 'Deferred COI Uploaded', %s, CURRENT_TIMESTAMP);
                        ''',
                        (
                            sub_id,
                            f"1099 Partner {partner.get('company_name')} (SUB-#{int(sub_id):04d}) uploaded deferred Certificate of Insurance (COI: {extracted.get('coi_carrier') or 'On File'}) via receipt portal. Stage advanced to Docs Under Review.",
                        ),
                    )
            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass
            if tag == 'COI' and partner.get('msa_signed'):
                try:
                    from core.services.notification_service import send_subcontractor_onboarding_completed_notifications
                    send_subcontractor_onboarding_completed_notifications({
                        'partner_id': sub_id,
                        'company_name': partner.get('company_name'),
                        'contact_name': partner.get('contact_name'),
                        'email': partner.get('email'),
                        'phone': partner.get('phone'),
                        'street_address': partner.get('street_address'),
                        'city': partner.get('city'),
                        'state': partner.get('state'),
                        'zip_code': partner.get('zip_code'),
                        'tax_classification': partner.get('tax_classification'),
                        'coi_status': 'File Uploaded (Review)',
                        'onboarding_status': 'Docs Under Review',
                        'msa_signer_name': partner.get('msa_signer_name') or partner.get('contact_name'),
                        'onboarding_token': token.strip(),
                    })
                except Exception as notify_err:
                    current_app.logger.warning(f"[DEFERRED_COI_NOTIFY_WARN] {notify_err}")
            safe_extracted = (
                {**extracted, 'ein_or_ssn': extracted.get('ein_masked') or extracted.get('ein_or_ssn') or ''}
                if tag == 'W9'
                else extracted
            )
            return jsonify({
                'status': 'success',
                'doc_type': tag,
                'file_name': safe_name,
                'extracted': safe_extracted,
                'vault_receipt': vault_receipt,
                'onboarding_status': 'Docs Under Review' if (tag == 'COI' and partner.get('msa_signed')) else partner.get('onboarding_status'),
                'coi_status': 'File Uploaded (Review)' if tag == 'COI' else partner.get('coi_status'),
                'download_url': f"/onboard/subcontractor/{token.strip()}/download/{'w9' if tag == 'W9' else 'coi'}",
                'rate_limit_remaining': remaining_quota,
            })
    except Exception as err:
        conn.rollback()
        current_app.logger.error(f"[SUBCONTRACTOR_EXTRACT_ERROR] {err}")
        return jsonify({'status': 'error', 'message': 'Unable to process uploaded document. Please verify the file and try again.'}), 500
    finally:
        if conn:
            conn.close()


@public_bp.route('/onboard/subcontractor/<token>/submit', methods=['POST'], endpoint='subcontractor_onboarding_submit')
def subcontractor_onboarding_submit(token: str):
    """
    Finalizes the pre-filled 1099 Subcontractor Onboarding submission (SEC-002 hardened):
    1. Saves verified/extracted W-9 business address, encrypted 9-digit Tax ID, and classification.
    2. Locks executed legal entity, Tax ID, and signer identity once msa_signed = TRUE against anonymous overwrite.
    3. Handles COI upload or holds status at 'Pending COI' per executive policy.
    4. Generates both locked PDF and HTML tamper-evident signed Master Subcontractor Agreement (MSA)
       + Texas DWC-83 certificates with SHA-256 cryptographic signature hash.
    5. Dispatches executive & partner notifications.
    """
    import json
    from datetime import datetime as dt_cls
    from flask_login import current_user
    from werkzeug.utils import secure_filename
    from core.services.database import get_db
    from core.services.sanitizer import (
        clean_phone,
        clean_email,
        clean_city,
        clean_zip,
        clean_ein_or_ssn,
        validate_federal_tax_id,
    )
    from core.services.security_logger import extract_client_ip, log_security_event
    from database.schema_engine import ensure_subcontractor_onboarding_schema
    from core.services.subcontractor_doc_extractor import (
        check_extraction_rate_limit,
        extract_subcontractor_document_metadata,
        generate_signed_msa_dwc83_certificate_html,
        generate_signed_msa_dwc83_certificate_pdf,
        generate_signed_substitute_w9_pdf,
        compute_msa_signature_hash,
        encrypt_and_mask_subcontractor_tin,
        deposit_subcontractor_document_vault,
    )

    client_ip = extract_client_ip()
    allowed, _ = check_extraction_rate_limit(f"submit:{token}:{client_ip}", limit=10, window_seconds=600)
    if not allowed:
        return jsonify({
            'status': 'error',
            'code': 'RATE_LIMIT_EXCEEDED',
            'message': 'Too many onboarding submission attempts. Please wait a few minutes and try again.',
        }), 429

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        ensure_subcontractor_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "SubcontractorPartners" WHERE onboarding_token = %s LIMIT 1;', (token,))
            row = cur.fetchone()
            if not row:
                return jsonify({'status': 'error', 'message': 'Invalid onboarding link.'}), 404
            partner = dict(row)
            if _is_onboarding_token_expired(partner):
                return jsonify({
                    'status': 'error',
                    'code': 'TOKEN_EXPIRED',
                    'message': 'This onboarding link has expired after 30 days. Please renew your link to submit.',
                }), 410
            sub_id = partner['id']

            vault_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'vault', 'hr_documents'))
            os.makedirs(vault_dir, exist_ok=True)

            w9_file_url = partner.get('w9_file_url')
            coi_file_url = partner.get('coi_file_url')
            w9_ext_data = {}
            coi_ext_data = {}

            # Handle direct file attachments if not already uploaded via AJAX
            import re as _re_tin_submit
            from core.security import inspect_and_sanitize_file_upload
            if 'w9_file' in request.files and request.files['w9_file'].filename:
                wf = request.files['w9_file']
                w_bytes = wf.read()
                if w_bytes:
                    w_airlock = inspect_and_sanitize_file_upload(wf.filename, w_bytes)
                    if not w_airlock.get('allowed'):
                        return jsonify({'status': 'error', 'message': f"W-9 rejected by security airlock: {w_airlock.get('rejection_reason')}"}), 400
                    clean_wfn = secure_filename(wf.filename)
                    w9_ext_data = extract_subcontractor_document_metadata(
                        w_bytes, clean_wfn, doc_type='w9', partner_row=partner
                    )
                    ext_tin_str = str(w9_ext_data.get('ein_or_ssn') or '').strip()
                    if (
                        str(w9_ext_data.get('tax_id_mode') or '').lower() == 'ssn'
                        or bool(_re_tin_submit.match(r'^(\*{3}|\d{3})-(\*{2}|\d{2})-\d{4}$', ext_tin_str))
                    ):
                        return jsonify({
                            'status': 'error',
                            'code': 'SSN_NOT_PERMITTED_EIN_REQUIRED',
                            'message': (
                                'Commercial Privacy Policy: For your privacy protection, HWB Cleaning does not collect or store '
                                'personal Social Security Numbers (SSN). Please provide a 9-digit Federal Business EIN (XX-XXXXXXX) '
                                'or obtain a free IRS EIN in 2 minutes at irs.gov/ein.'
                            ),
                        }), 400
                    w9_file_url = f"sub_{sub_id}_W9_{int(dt_cls.now().timestamp())}_{clean_wfn}"
                    deposit_subcontractor_document_vault(
                        conn=conn,
                        subcontractor_id=sub_id,
                        doc_type='w9',
                        file_key=w9_file_url,
                        original_filename=clean_wfn,
                        raw_bytes=w_bytes,
                        mime_type=wf.mimetype or 'application/pdf',
                        uploaded_by='subcontractor_portal_submit',
                        uploaded_ip=extract_client_ip(),
                        vault_dir=vault_dir,
                    )

            if 'coi_file' in request.files and request.files['coi_file'].filename:
                cf = request.files['coi_file']
                c_bytes = cf.read()
                if c_bytes:
                    c_airlock = inspect_and_sanitize_file_upload(cf.filename, c_bytes)
                    if not c_airlock.get('allowed'):
                        return jsonify({'status': 'error', 'message': f"COI rejected by security airlock: {c_airlock.get('rejection_reason')}"}), 400
                    clean_cfn = secure_filename(cf.filename)
                    coi_file_url = f"sub_{sub_id}_COI_{int(dt_cls.now().timestamp())}_{clean_cfn}"
                    deposit_subcontractor_document_vault(
                        conn=conn,
                        subcontractor_id=sub_id,
                        doc_type='coi',
                        file_key=coi_file_url,
                        original_filename=clean_cfn,
                        raw_bytes=c_bytes,
                        mime_type=cf.mimetype or 'application/pdf',
                        uploaded_by='subcontractor_portal_submit',
                        uploaded_ip=extract_client_ip(),
                        vault_dir=vault_dir,
                    )
                    coi_ext_data = extract_subcontractor_document_metadata(
                        c_bytes, clean_cfn, doc_type='coi', partner_row=partner
                    )

            w9_mode = (request.form.get('w9_mode') or 'upload').strip().lower()
            if not w9_file_url and w9_mode != 'digital':
                return jsonify({
                    'status': 'error',
                    'message': 'Please upload your signed IRS Form W-9 in Step 1 (or choose "Generate My Digital W-9 Automatically") before submitting.'
                }), 400

            company_name = (request.form.get('company_name') or w9_ext_data.get('company_name') or partner.get('company_name') or '').strip()
            legal_entity_name = (request.form.get('legal_entity_name') or w9_ext_data.get('legal_entity_name') or partner.get('legal_entity_name') or partner.get('contact_name') or '').strip()
            tax_classification = (request.form.get('tax_classification') or w9_ext_data.get('tax_classification') or partner.get('tax_classification') or 'LLC').strip()
            requested_tax_id_mode = (request.form.get('tax_id_mode') or w9_ext_data.get('tax_id_mode') or '').strip().lower()

            raw_tin_candidate = (
                request.form.get('ein_or_ssn')
                or w9_ext_data.get('ein_or_ssn')
                or partner.get('ein_or_ssn')
                or ''
            ).strip()

            # SEC-003 Commercial Business EIN-Only Enforcement (Zero Personal SSN Collection):
            if (
                requested_tax_id_mode == 'ssn'
                or bool(_re_tin_submit.match(r'^(\*{3}|\d{3})-(\*{2}|\d{2})-\d{4}$', raw_tin_candidate))
            ):
                try:
                    log_security_event(
                        event_category='DATA_LIFECYCLE',
                        event_action='SUBCONTRACTOR_SUBMIT_SSN_REJECTED_BY_POLICY',
                        severity='INFO',
                        endpoint='/onboard/subcontractor/[REDACTED_TOKEN]/submit',
                        status_code=400,
                        details={
                            'subcontractor_id': sub_id,
                            'policy': 'SEC-003 Commercial EIN-Only',
                            'ssn_persisted': False,
                        },
                    )
                except Exception:
                    pass
                return jsonify({
                    'status': 'error',
                    'code': 'SSN_NOT_PERMITTED_EIN_REQUIRED',
                    'message': (
                        'Commercial Privacy Policy: For your privacy protection, HWB Cleaning does not collect or store '
                        'personal Social Security Numbers (SSN). Please enter a 9-digit Federal Business EIN (XX-XXXXXXX). '
                        'Sole proprietors and Single-Member LLCs can obtain a free EIN online in 2 minutes at irs.gov/ein.'
                    ),
                }), 400

            tin_valid, tin_val_or_err, resolved_tin_mode = validate_federal_tax_id(
                raw_tin_candidate,
                tax_id_mode='ein',
                tax_classification='LLC',
                allow_masked_existing=True,
            )
            if not tin_valid:
                return jsonify({
                    'status': 'error',
                    'message': tin_val_or_err,
                }), 400

            raw_ein_input = clean_ein_or_ssn(
                tin_val_or_err,
                tax_classification='LLC',
                tax_id_mode='ein',
            )
            masked_tin, last4_tin, encrypted_tin = encrypt_and_mask_subcontractor_tin(
                raw_ein_input,
                tax_id_mode='ein',
            )
            ein_or_ssn = masked_tin or raw_ein_input
            street_address = (request.form.get('street_address') or w9_ext_data.get('street_address') or partner.get('street_address') or '').strip()
            city = clean_city(request.form.get('city') or w9_ext_data.get('city') or partner.get('city') or '')
            state = (request.form.get('state') or w9_ext_data.get('state') or partner.get('state') or 'TX').strip().upper()[:2]
            zip_code = clean_zip(request.form.get('zip_code') or w9_ext_data.get('zip_code') or partner.get('zip_code') or '')
            contact_name = (request.form.get('contact_name') or partner.get('contact_name') or '').strip()
            phone = clean_phone(request.form.get('phone') or partner.get('phone') or '')
            email = clean_email(request.form.get('email') or partner.get('email') or '')
            try:
                crew_size = int(request.form.get('crew_size') or partner.get('crew_size') or 2)
            except (ValueError, TypeError):
                crew_size = 2

            coi_carrier = (request.form.get('coi_carrier') or coi_ext_data.get('coi_carrier') or partner.get('coi_carrier') or '').strip()
            coi_policy_number = (request.form.get('coi_policy_number') or coi_ext_data.get('coi_policy_number') or partner.get('coi_policy_number') or '').strip()
            coi_expiration_date = (request.form.get('coi_expiration_date') or coi_ext_data.get('coi_expiration_date') or None)
            if coi_expiration_date == '':
                coi_expiration_date = None

            msa_signer_name = (request.form.get('msa_signer_name') or contact_name).strip()
            msa_signer_title = (request.form.get('msa_signer_title') or 'Owner / Authorized Principal').strip()
            msa_agreed = str(request.form.get('msa_agreed', 'true')).lower() in ('true', '1', 'yes', 'on')
            dwc83_agreed = str(request.form.get('dwc83_agreed', 'true')).lower() in ('true', '1', 'yes', 'on')

            if not ein_or_ssn or not street_address or not msa_signer_name:
                return jsonify({
                    'status': 'error',
                    'message': 'Federal Tax ID (EIN/SSN), Street Address, and Electronic Signature Name are required.'
                }), 400
            if not msa_agreed or not dwc83_agreed:
                return jsonify({
                    'status': 'error',
                    'message': 'You must agree to both the Master Subcontractor Agreement and the Texas DWC Form-83 affirmation.'
                }), 400

            # SEC-002 Post-Execution Contract & Tax ID Immutability Lock:
            # Once msa_signed = TRUE, unauthenticated portal callers cannot overwrite the executed
            # legal entity name, business name, signer name, or verified Tax ID.
            is_admin_override = bool(getattr(current_user, 'is_authenticated', False))
            if bool(partner.get('msa_signed')) and not is_admin_override:
                locked_co = (partner.get('company_name') or '').strip()
                locked_legal = (partner.get('legal_entity_name') or '').strip()
                locked_signer = (partner.get('msa_signer_name') or '').strip()
                locked_last4 = (partner.get('w9_ein_last4') or '').strip()
                tamper_fields = []
                if locked_co and company_name.lower() != locked_co.lower():
                    tamper_fields.append('company_name')
                if locked_legal and legal_entity_name.lower() != locked_legal.lower():
                    tamper_fields.append('legal_entity_name')
                if locked_signer and msa_signer_name.lower() != locked_signer.lower():
                    tamper_fields.append('msa_signer_name')
                if locked_last4 and last4_tin and last4_tin != locked_last4:
                    tamper_fields.append('ein_or_ssn')
                if tamper_fields:
                    try:
                        log_security_event(
                            event_category='INTEGRITY_SHIELD',
                            event_action='SUBCONTRACTOR_POST_SIGN_TAMPER_BLOCKED',
                            severity='WARNING',
                            endpoint='/onboard/subcontractor/[REDACTED_TOKEN]/submit',
                            status_code=403,
                            details={
                                'subcontractor_id': sub_id,
                                'tamper_fields': tamper_fields,
                                'ip': extract_client_ip(),
                            },
                        )
                    except Exception:
                        pass
                    return jsonify({
                        'status': 'error',
                        'code': 'CONTRACT_ALREADY_EXECUTED_LOCKED',
                        'message': (
                            'Your Master Subcontractor Agreement and Form W-9 have already been executed and locked. '
                            'To update your legal entity name, Tax ID, or authorized signer, please contact HWB Operations.'
                        ),
                    }), 403

            # BUG-182: Salted Tax-ID HMAC Duplicate Gate, Contact Collision Check & Active W-2 Dual-Engagement Block
            from core.security import compute_tax_id_hmac
            submit_ein_hmac = compute_tax_id_hmac(raw_ein_input)
            if submit_ein_hmac:
                cur.execute(
                    'SELECT id, company_name FROM "SubcontractorPartners" '
                    'WHERE ein_hmac = %s AND id <> %s LIMIT 1;',
                    (submit_ein_hmac, sub_id),
                )
                dup_ein_row = cur.fetchone()
                if dup_ein_row:
                    return jsonify({
                        'status': 'error',
                        'code': 'DUPLICATE_EIN_DETECTED',
                        'message': (
                            'This 9-digit Federal Business EIN is already registered to another '
                            'subcontractor partner account. Please contact HWB Operations at (214) 586-0257.'
                        ),
                    }), 409

            sub_phone_digits = _re_tin_submit.sub(r'\D', '', phone or '')[-10:]
            sub_email_norm = (email or '').strip().lower()
            if len(sub_phone_digits) == 10 or sub_email_norm:
                cur.execute(
                    '''
                    SELECT id, company_name FROM "SubcontractorPartners"
                    WHERE id <> %s AND (
                        (%s <> '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s)
                        OR (%s <> '' AND LOWER(BTRIM(COALESCE(email, ''))) = %s)
                    )
                    LIMIT 1;
                    ''',
                    (sub_id, sub_phone_digits, sub_phone_digits, sub_email_norm, sub_email_norm),
                )
                dup_contact_sub = cur.fetchone()
                if dup_contact_sub:
                    return jsonify({
                        'status': 'error',
                        'code': 'DUPLICATE_CONTACT_DETECTED',
                        'message': (
                            'That phone number or email address is already linked to another subcontractor '
                            'partner account. Please contact HWB Operations at (214) 586-0257.'
                        ),
                    }), 409

                cur.execute(
                    '''
                    SELECT id, employee_number FROM "Employees"
                    WHERE employment_status = 'Active' AND (
                        (%s <> '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s)
                        OR (%s <> '' AND LOWER(BTRIM(COALESCE(email, ''))) = %s)
                    )
                    LIMIT 1;
                    ''',
                    (sub_phone_digits, sub_phone_digits, sub_email_norm, sub_email_norm),
                )
                active_w2_row = cur.fetchone()
                if active_w2_row:
                    return jsonify({
                        'status': 'error',
                        'code': 'ACTIVE_W2_DUAL_ENGAGEMENT_BLOCKED',
                        'message': (
                            'Active W-2 employees cannot simultaneously complete 1099 subcontractor onboarding. '
                            'Please contact HWB Human Resources at (214) 586-0257.'
                        ),
                    }), 409

            signer_ip = extract_client_ip()
            now_dt = dt_cls.now()
            ts_int = int(now_dt.timestamp())
            signed_at_display = now_dt.strftime('%m/%d/%Y %I:%M %p CST')

            # Generate signed MSA & TX DWC-83 Compliance Certificate (Both Locked PDF and HTML Mirror)
            cert_context = dict(partner)
            cert_context.update({
                'company_name': company_name,
                'legal_entity_name': legal_entity_name,
                'tax_classification': tax_classification,
                'ein_or_ssn': ein_or_ssn,
                'street_address': street_address,
                'city': city,
                'state': state,
                'zip_code': zip_code,
                'phone': phone,
                'email': email,
            })
            sig_hash = compute_msa_signature_hash(
                cert_context, msa_signer_name, msa_signer_title, signer_ip, signed_at_display
            )

            # If contractor chose Digital Substitute W-9 mode and did not upload a PDF file, generate and vault it automatically
            if not w9_file_url and w9_mode == 'digital':
                w9_sub_pdf_bytes = generate_signed_substitute_w9_pdf(
                    cert_context,
                    msa_signer_name,
                    msa_signer_title,
                    signer_ip,
                    signed_at_display,
                    signature_hash=sig_hash,
                )
                w9_file_url = f"sub_{sub_id}_W9_Substitute_Signed_{ts_int}.pdf"
                deposit_subcontractor_document_vault(
                    conn=conn,
                    subcontractor_id=sub_id,
                    doc_type='w9',
                    file_key=w9_file_url,
                    original_filename=w9_file_url,
                    raw_bytes=w9_sub_pdf_bytes,
                    mime_type='application/pdf',
                    uploaded_by=msa_signer_name or 'subcontractor_portal_digital_w9',
                    uploaded_ip=signer_ip,
                    vault_dir=vault_dir,
                )
            cert_html = generate_signed_msa_dwc83_certificate_html(
                cert_context, msa_signer_name, msa_signer_title, signer_ip, signed_at_display, signature_hash=sig_hash
            )
            cert_pdf_bytes = generate_signed_msa_dwc83_certificate_pdf(
                cert_context, msa_signer_name, msa_signer_title, signer_ip, signed_at_display, signature_hash=sig_hash
            )
            msa_pdf_filename = f"sub_{sub_id}_MSA_DWC83_Signed_{ts_int}.pdf"
            deposit_subcontractor_document_vault(
                conn=conn,
                subcontractor_id=sub_id,
                doc_type='msa',
                file_key=msa_pdf_filename,
                original_filename=msa_pdf_filename,
                raw_bytes=cert_pdf_bytes,
                mime_type='application/pdf',
                uploaded_by=msa_signer_name or 'subcontractor_portal_submit',
                uploaded_ip=signer_ip,
                vault_dir=vault_dir,
            )
            deposit_subcontractor_document_vault(
                conn=conn,
                subcontractor_id=sub_id,
                doc_type='dwc83',
                file_key=msa_pdf_filename,
                original_filename=msa_pdf_filename,
                raw_bytes=cert_pdf_bytes,
                mime_type='application/pdf',
                uploaded_by=msa_signer_name or 'subcontractor_portal_submit',
                uploaded_ip=signer_ip,
                vault_dir=vault_dir,
            )

            # Determine COI & Onboarding Status per CEO Directive A2 (never downgrade Approved / Active)
            has_coi_file = bool(coi_file_url)
            already_approved = (partner.get('onboarding_status') == 'Approved / Active')
            if already_approved:
                new_coi_status = 'Verified' if partner.get('coi_status') == 'Verified' else ('File Uploaded (Review)' if has_coi_file else partner.get('coi_status') or 'Pending')
                new_onboarding_status = 'Approved / Active'
                new_partner_status = 'Active Partner'
                completion_msg = (
                    f"Your updated compliance details for <strong>SUB-#{int(sub_id):04d}</strong> have been saved. "
                    f"Your partner status remains <strong>Approved / Active</strong>."
                )
            elif has_coi_file:
                new_coi_status = 'File Uploaded (Review)'
                new_onboarding_status = 'Docs Under Review'
                new_partner_status = 'Docs Submitted'
                completion_msg = (
                    f"Your Form W-9, Certificate of Insurance (COI), and signed Master Subcontractor Agreement "
                    f"&amp; Texas DWC-83 PDF have been saved under <strong>SUB-#{int(sub_id):04d}</strong>. "
                    f"Our operations team has been notified for final partner activation."
                )
            else:
                new_coi_status = 'Pending'
                new_onboarding_status = 'Pending COI'
                new_partner_status = 'Pending COI'
                completion_msg = (
                    f"Your Form W-9, extracted address/Tax ID, and signed Master Subcontractor Agreement "
                    f"&amp; Texas DWC-83 PDF have been saved under <strong>SUB-#{int(sub_id):04d}</strong>! "
                    f"Because your Certificate of Insurance (COI) was not uploaded yet, your profile is held at "
                    f"<strong>Pending COI</strong>. You can revisit this same link anytime to upload your COI."
                )

            cur.execute(
                '''
                UPDATE "SubcontractorPartners"
                SET company_name = %s,
                    legal_entity_name = %s,
                    tax_classification = %s,
                    ein_or_ssn = %s,
                    w9_ein_last4 = COALESCE(NULLIF(%s, ''), w9_ein_last4),
                    w9_tin_encrypted = COALESCE(%s, w9_tin_encrypted),
                    ein_hmac = COALESCE(%s, ein_hmac),
                    street_address = %s,
                    city = %s,
                    state = %s,
                    zip_code = %s,
                    contact_name = %s,
                    phone = %s,
                    email = %s,
                    crew_size = %s,
                    w9_file_url = %s,
                    w9_status = 'Verified',
                    coi_file_url = %s,
                    coi_status = %s,
                    coi_carrier = COALESCE(NULLIF(%s, ''), coi_carrier),
                    coi_policy_number = COALESCE(NULLIF(%s, ''), coi_policy_number),
                    coi_expiration_date = COALESCE(%s::date, coi_expiration_date),
                    dwc83_signed = TRUE,
                    dwc83_file_url = %s,
                    msa_signed = TRUE,
                    msa_signer_name = %s,
                    msa_signer_title = %s,
                    msa_signed_at = CURRENT_TIMESTAMP,
                    msa_signer_ip = %s,
                    msa_signature_hash = %s,
                    msa_file_url = %s,
                    onboarding_status = %s,
                    onboarding_completed_at = CURRENT_TIMESTAMP,
                    status = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s;
                ''',
                (
                    company_name,
                    legal_entity_name,
                    tax_classification,
                    ein_or_ssn,
                    last4_tin,
                    encrypted_tin,
                    submit_ein_hmac,
                    street_address,
                    city,
                    state,
                    zip_code,
                    contact_name,
                    phone,
                    email,
                    crew_size,
                    w9_file_url,
                    coi_file_url,
                    new_coi_status,
                    coi_carrier,
                    coi_policy_number,
                    coi_expiration_date,
                    msa_pdf_filename,
                    msa_signer_name,
                    msa_signer_title,
                    signer_ip,
                    sig_hash,
                    msa_pdf_filename,
                    new_onboarding_status,
                    new_partner_status,
                    sub_id,
                ),
            )

            cur.execute(
                '''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, timestamp)
                VALUES (%s, 'Subcontractor', '1099 Onboarding Submitted', %s, CURRENT_TIMESTAMP);
                ''',
                (
                    sub_id,
                    f"1099 Partner {company_name} (SUB-#{int(sub_id):04d}) submitted W-9 ({tax_classification}), address ({street_address}, {city}, {state} {zip_code}), and e-signed MSA + TX DWC-83 PDF by {msa_signer_name} (SHA-256: {sig_hash[:12]}...). Stage: {new_onboarding_status}.",
                ),
            )
            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass

            notify_payload = {
                'partner_id': sub_id,
                'company_name': company_name,
                'contact_name': contact_name,
                'email': email,
                'phone': phone,
                'street_address': street_address,
                'city': city,
                'state': state,
                'zip_code': zip_code,
                'tax_classification': tax_classification,
                'coi_status': new_coi_status,
                'onboarding_status': new_onboarding_status,
                'msa_signer_name': msa_signer_name,
                'onboarding_token': token.strip(),
            }
            is_test_email = any(
                str(email or '').lower().endswith(dom)
                for dom in ('@example.com', '@example.org', '@example.net', '@test.com', '@localhost')
            )
            if not current_app.config.get('TESTING') and not is_test_email:
                try:
                    from core.services.notification_service import send_subcontractor_onboarding_completed_notifications
                    send_subcontractor_onboarding_completed_notifications(notify_payload)
                except Exception as notify_err:
                    current_app.logger.warning(f"[ONBOARDING_NOTIFY_WARN] {notify_err}")

            return jsonify({
                'status': 'success',
                'partner_id': sub_id,
                'reference_code': f"SUB-#{int(sub_id):04d}",
                'company_name': company_name,
                'legal_entity_name': legal_entity_name,
                'tax_classification': tax_classification,
                'masked_tin': ein_or_ssn,
                'street_address': street_address,
                'city': city,
                'state': state,
                'zip_code': zip_code,
                'contact_name': contact_name,
                'email': email,
                'phone': phone,
                'coi_carrier': coi_carrier or '',
                'coi_policy_number': coi_policy_number or '',
                'coi_expiration_date': str(coi_expiration_date or ''),
                'msa_signer_name': msa_signer_name,
                'msa_signer_title': msa_signer_title,
                'receipt_timestamp': signed_at_display,
                'w9_status': 'Verified',
                'onboarding_status': new_onboarding_status,
                'coi_status': new_coi_status,
                'has_coi_uploaded': bool(coi_file_url),
                'coi_uploaded': bool(coi_file_url),
                'msa_certificate_file': msa_pdf_filename,
                'msa_signature_hash': sig_hash,
                'w9_download_url': f"/onboard/subcontractor/{token.strip()}/download/w9",
                'msa_download_url': f"/onboard/subcontractor/{token.strip()}/download/msa",
                'coi_download_url': f"/onboard/subcontractor/{token.strip()}/download/coi" if coi_file_url else '',
                'message': completion_msg,
            })
    except Exception as err:
        conn.rollback()
        current_app.logger.error(f"[SUBCONTRACTOR_SUBMIT_ERROR] {err}")
        return jsonify({'status': 'error', 'message': 'Unable to complete onboarding submission. Please verify your entries and try again.'}), 500
    finally:
        if conn:
            conn.close()


# ==============================================================================
# W-2 EMPLOYEE SELF-SERVICE ONBOARDING PORTAL & AUTO-EXTRACTION (HWB-QMS-7.6)
# ==============================================================================

@public_bp.route('/onboard/employee/<token>', methods=['GET'])
def employee_onboarding_portal(token: str):
    """
    Renders the pre-filled 4-Stage Self-Service W-2 Employee Onboarding Portal
    (/onboard/employee/<token>) with Form W-4, Form I-9, State ID, Direct Deposit
    auto-extraction, Job Description e-signature, and SEC-005 Dual-Stage Link
    Expiration (7-day unopened / 14-day active) + Zero-Data Expired Lock Screen.
    """
    import hashlib
    from core.services.security_logger import log_security_event
    from database.schema_engine import ensure_employee_onboarding_schema
    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        ensure_employee_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                '''
                SELECT e.*,
                       jp.position_code AS job_position_code,
                       jp.title AS job_position_title,
                       jp.summary AS job_position_summary,
                       jp.key_responsibilities AS job_position_responsibilities
                FROM "Employees" e
                LEFT JOIN "JobPositions" jp ON e.job_position_id = jp.id
                WHERE e.onboarding_token = %s
                LIMIT 1;
                ''',
                (token.strip(),),
            )
            emp = cur.fetchone()
            if not emp:
                return render_template('404.html'), 404

            emp_dict = dict(emp)
            emp_id = emp_dict['id']
            emp_num = emp_dict.get('employee_number') or f"HWB-EMP-{emp_id}"
            token_expired = _is_onboarding_token_expired(emp_dict)

            # Stamp onboarding_first_opened_at on first valid visit and set 14-day active completion window
            if not token_expired and not emp_dict.get('onboarding_first_opened_at'):
                try:
                    cur.execute(
                        '''
                        UPDATE "Employees"
                        SET onboarding_first_opened_at = CURRENT_TIMESTAMP,
                            onboarding_token_expires_at = CURRENT_TIMESTAMP + INTERVAL '14 days'
                        WHERE id = %s;
                        ''',
                        (emp_id,),
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()

            current_docs = []
            if not token_expired:
                cur.execute(
                    '''
                    SELECT id, document_type, file_name, version_number, sha256_checksum, created_at
                    FROM "EmployeeDocuments"
                    WHERE employee_id = %s AND is_current = TRUE
                    ORDER BY created_at DESC;
                    ''',
                    (emp_id,),
                )
                current_docs = cur.fetchall()

            # SEC-005 Zero-Data Lock Screen on Expired Links:
            # Never pass pre-filled PII, home address, phone, email, SSN, W-4, or bank details to Jinja2 when expired.
            if token_expired:
                raw_email = str(emp_dict.get('email') or '').strip()
                has_email = bool('@' in raw_email)
                emp_render = {
                    'id': emp_id,
                    'employee_number': emp_num,
                    'first_name': emp_dict.get('first_name') or 'Team Member',
                    'masked_email': _mask_partner_email_hint(raw_email) if has_email else '',
                    'has_email': has_email,
                    'onboarding_token': token.strip(),
                    'onboarding_packet_signed': False,
                    'w4_step2_multiple_jobs': False,
                }
            else:
                raw_email = str(emp_dict.get('email') or '').strip()
                emp_dict['has_email'] = bool('@' in raw_email)
                emp_render = emp_dict

            try:
                log_security_event(
                    event_category='DATA_LIFECYCLE',
                    event_action='EMPLOYEE_EXPIRED_PORTAL_LOCKED' if token_expired else 'EMPLOYEE_PORTAL_VIEWED',
                    severity='WARNING' if token_expired else 'INFO',
                    endpoint='/onboard/employee/[REDACTED_TOKEN]',
                    details={
                        'employee_id': emp_id,
                        'employee_number': emp_num,
                        'token_sha256_prefix': hashlib.sha256(token.strip().encode('utf-8')).hexdigest()[:16],
                        'submitted': bool(emp_dict.get('onboarding_packet_signed')) and not token_expired,
                        'token_expired': token_expired,
                        'pii_scrubbed': bool(token_expired),
                    },
                )
            except Exception:
                pass

        return render_template(
            'employee_onboarding_portal.html',
            employee=emp_render,
            current_docs=current_docs,
            token=token.strip(),
            token_expired=token_expired,
        )
    finally:
        if conn:
            conn.close()


@public_bp.route('/onboard/employee/<token>/renew', methods=['POST'], endpoint='employee_onboarding_renew')
@public_bp.route('/onboard/employee/<token>/renew-link', methods=['POST'], endpoint='employee_onboarding_renew_link')
def employee_onboarding_renew(token: str):
    """
    Renews a W-2 employee onboarding magic link (SEC-005):
    - Protected by sliding-window rate limiting per token and client IP (5 per 10 minutes).
    - Phone-only cleaners without an email on file cannot self-unlock an expired URL in-browser;
      returns 403 PHONE_ONLY_CONTACT_HR so HR re-issues a verified SMS link from Backoffice.
    - When expired (or rotation requested) and an email is on file, rotates onboarding_token to a
      fresh cryptographic token, resets onboarding_first_opened_at = NULL with a 7-day unopened
      invite window, and emails the new link exclusively to the registered inbox.
    """
    import hashlib
    import secrets
    from core.services.security_logger import extract_client_ip, log_security_event
    from core.services.subcontractor_doc_extractor import check_extraction_rate_limit
    from database.schema_engine import ensure_employee_onboarding_schema
    from core.services.notification_service import build_canonical_portal_url, send_employee_onboarding_invite_email

    clean_tok = token.strip()
    client_ip = extract_client_ip()
    allowed, _ = check_extraction_rate_limit(f"emp_renew:{clean_tok}:{client_ip}", limit=5, window_seconds=600)
    if not allowed:
        return jsonify({
            'status': 'error',
            'code': 'RATE_LIMIT_EXCEEDED',
            'message': 'Too many link renewal attempts. Please wait 10 minutes and try again.',
        }), 429

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        ensure_employee_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "Employees" WHERE onboarding_token = %s LIMIT 1;', (clean_tok,))
            row = cur.fetchone()
            if not row:
                return jsonify({'status': 'error', 'message': 'Invalid onboarding link.'}), 404
            emp = dict(row)
            emp_id = emp['id']
            emp_status = str(emp.get('employment_status') or '').strip()
            badge_st = str(emp.get('badge_status') or '').strip()
            if emp_status in ('Terminated', 'Fired', 'Suspended') or badge_st == 'Revoked':
                try:
                    log_security_event(
                        event_category='DATA_LIFECYCLE',
                        event_action='EMPLOYEE_RENEW_BLOCKED_INACTIVE',
                        severity='WARNING',
                        endpoint='/onboard/employee/[REDACTED_TOKEN]/renew',
                        details={
                            'employee_id': emp_id,
                            'employee_number': emp.get('employee_number'),
                            'employment_status': emp_status,
                            'badge_status': badge_st,
                        },
                    )
                except Exception:
                    pass
                return jsonify({
                    'status': 'error',
                    'code': 'EMPLOYMENT_INACTIVE_LOCKED',
                    'message': 'This onboarding link is no longer active. Please contact HWB Operations at (214) 586-0257 for assistance.',
                }), 403

            raw_email = str(emp.get('email') or '').strip()
            has_email = bool('@' in raw_email)
            was_expired = _is_onboarding_token_expired(emp)
            force_rotate = str(request.args.get('rotate') or request.form.get('rotate') or '').lower() in ('1', 'true', 'yes')
            should_rotate = bool(was_expired or force_rotate)

            if should_rotate and not has_email:
                try:
                    log_security_event(
                        event_category='DATA_LIFECYCLE',
                        event_action='EMPLOYEE_RENEW_BLOCKED_NO_EMAIL',
                        severity='WARNING',
                        endpoint='/onboard/employee/[REDACTED_TOKEN]/renew',
                        details={
                            'employee_id': emp_id,
                            'employee_number': emp.get('employee_number'),
                            'was_expired': was_expired,
                            'token_sha256_prefix': hashlib.sha256(clean_tok.encode('utf-8')).hexdigest()[:16],
                        },
                    )
                except Exception:
                    pass
                return jsonify({
                    'status': 'error',
                    'code': 'PHONE_ONLY_CONTACT_HR',
                    'message': 'No email address is on file for this employee ID. For your protection, expired links stay locked. Please call or text HWB Operations at (214) 586-0257 so HR can text you a fresh onboarding link.',
                }), 403

            active_token = f"emp_{emp_id}_{secrets.token_urlsafe(24)}" if should_rotate else clean_tok
            if should_rotate:
                cur.execute(
                    '''
                    UPDATE "Employees"
                    SET onboarding_token = %s,
                        onboarding_first_opened_at = NULL,
                        onboarding_invited_at = CURRENT_TIMESTAMP,
                        onboarding_token_expires_at = CURRENT_TIMESTAMP + INTERVAL '7 days',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                    ''',
                    (active_token, emp_id),
                )
            else:
                cur.execute(
                    '''
                    UPDATE "Employees"
                    SET onboarding_token = %s,
                        onboarding_token_expires_at = CURRENT_TIMESTAMP + INTERVAL '14 days',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                    ''',
                    (active_token, emp_id),
                )
            conn.commit()
            canonical_url = build_canonical_portal_url(f"/onboard/employee/{active_token}", "/work-with-us")
            email_sent = False
            if has_email and not current_app.config.get('TESTING'):
                try:
                    email_sent, _ = send_employee_onboarding_invite_email({
                        **emp,
                        'onboarding_token': active_token,
                        'onboarding_url': canonical_url,
                    })
                except Exception:
                    pass
            try:
                log_security_event(
                    event_category='DATA_LIFECYCLE',
                    event_action='EMPLOYEE_LINK_RENEWED',
                    severity='INFO',
                    endpoint='/onboard/employee/[REDACTED_TOKEN]/renew',
                    details={
                        'employee_id': emp_id,
                        'employee_number': emp.get('employee_number'),
                        'was_expired': was_expired,
                        'token_rotated': should_rotate,
                        'email_sent': email_sent,
                        'old_token_sha256_prefix': hashlib.sha256(clean_tok.encode('utf-8')).hexdigest()[:16],
                    },
                )
            except Exception:
                pass
            masked_email = _mask_partner_email_hint(raw_email)
            if should_rotate:
                return jsonify({
                    'status': 'success',
                    'token_rotated': True,
                    'email_sent': email_sent,
                    'masked_email': masked_email,
                    'message': f'For your security, a fresh W-2 onboarding link has been sent to {masked_email}.',
                })
            return jsonify({
                'status': 'success',
                'token_rotated': False,
                'email_sent': email_sent,
                'message': 'Your W-2 onboarding link has been renewed for 14 days.',
            })
    finally:
        if conn:
            conn.close()


@public_bp.route('/onboard/employee/<token>/download-packet', methods=['GET'], endpoint='employee_onboarding_download_packet')
@public_bp.route('/onboard/employee/<token>/download/<int:doc_id>', methods=['GET'], endpoint='employee_onboarding_download_doc')
def employee_onboarding_download_packet(token: str, doc_id: int = None):
    """
    Token-authenticated self-service download of a W-2 employee's signed Onboarding & Job Description
    PDF packet (or any of their own uploaded documents) from "EmployeeDocuments".
    """
    import io
    from flask import send_file
    from core.services.security_logger import log_security_event
    from database.schema_engine import ensure_employee_onboarding_schema
    from core.services.employee_doc_extractor import retrieve_employee_document_vault

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        ensure_employee_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "Employees" WHERE onboarding_token = %s LIMIT 1;', (token.strip(),))
            row = cur.fetchone()
            if not row:
                return jsonify({'status': 'error', 'message': 'Invalid onboarding link.'}), 404
            emp = dict(row)
            if _is_onboarding_token_expired(emp):
                return jsonify({
                    'status': 'error',
                    'code': 'TOKEN_EXPIRED',
                    'message': 'This onboarding link has expired. Please request a fresh link to download recorded documents.',
                }), 410

            emp_id = emp['id']
            target_doc_id = doc_id
            if not target_doc_id:
                cur.execute(
                    '''
                    SELECT id FROM "EmployeeDocuments"
                    WHERE employee_id = %s
                      AND (document_type ILIKE '%%W-2 Packet%%' OR document_type ILIKE '%%Job Description%%')
                    ORDER BY is_current DESC, created_at DESC
                    LIMIT 1;
                    ''',
                    (emp_id,),
                )
                doc_row = cur.fetchone()
                if doc_row:
                    target_doc_id = doc_row['id']

            if not target_doc_id:
                return jsonify({'status': 'error', 'message': 'No signed W-2 packet found on file yet.'}), 404

            cur.execute('SELECT employee_id FROM "EmployeeDocuments" WHERE id = %s LIMIT 1;', (target_doc_id,))
            owner_row = cur.fetchone()
            if not owner_row or int(owner_row['employee_id']) != int(emp_id):
                return jsonify({'status': 'error', 'message': 'Document not found for this employee.'}), 404

            doc_bundle = retrieve_employee_document_vault(conn, target_doc_id)
            if not doc_bundle:
                return jsonify({'status': 'error', 'message': 'Document payload not found.'}), 404

            log_security_event(
                event_category='DATA_LIFECYCLE',
                event_action='EMPLOYEE_PORTAL_DOC_DOWNLOAD',
                severity='INFO',
                details={
                    'employee_id': emp_id,
                    'employee_number': emp.get('employee_number'),
                    'document_id': target_doc_id,
                    'document_type': doc_bundle.get('document_type'),
                },
            )

            resp = send_file(
                io.BytesIO(doc_bundle['raw_bytes']),
                mimetype=doc_bundle.get('mime_type') or 'application/pdf',
                as_attachment=True,
                download_name=doc_bundle.get('file_name') or f"{emp.get('employee_number', 'W2')}_Packet.pdf",
            )
            resp.headers['X-Sigma-Vault-SHA256'] = doc_bundle.get('sha256_checksum') or ''
            return resp
    finally:
        if conn:
            conn.close()


@public_bp.route('/api/v1/employees/onboard/<token>/upload-doc', methods=['POST'])
def api_employee_portal_upload_doc(token: str):
    """
    Self-service W-2 portal document upload & auto-extraction endpoint.
    Accepts Form W-4, Driver License / State ID, Direct Deposit Void Check, or Form I-9,
    extracts structured fields, auto-populates Employees, and stores encrypted BYTEA in EmployeeDocuments.
    """
    from database.schema_engine import ensure_employee_onboarding_schema
    from core.services.employee_doc_extractor import (
        apply_extracted_fields_to_employee,
        deposit_employee_document_vault,
        extract_employee_document_auto,
    )

    f_obj = request.files.get('document') or request.files.get('file')
    if not f_obj or not f_obj.filename:
        return jsonify({'status': 'error', 'message': 'No document file provided.'}), 400

    doc_type = (request.form.get('document_type') or request.form.get('doc_type') or 'Form W-4').strip()
    raw_bytes = f_obj.read()
    if not raw_bytes:
        return jsonify({'status': 'error', 'message': 'Uploaded file is empty.'}), 400

    from core.security import inspect_and_sanitize_file_upload
    airlock = inspect_and_sanitize_file_upload(f_obj.filename, raw_bytes)
    if not airlock.get('allowed'):
        return jsonify({
            'status': 'error',
            'code': 'SEC11_FILE_AIRLOCK_REJECTED',
            'message': f"Security check blocked file upload: {airlock.get('rejection_reason')}",
        }), 400

    clean_fn = secure_filename(f_obj.filename)
    mime_type = f_obj.mimetype or 'application/pdf'
    signer_ip = extract_client_ip()

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        ensure_employee_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "Employees" WHERE onboarding_token = %s LIMIT 1;', (token.strip(),))
            emp = cur.fetchone()
            if not emp:
                return jsonify({'status': 'error', 'message': 'Invalid or expired onboarding token.'}), 404
            if _is_onboarding_token_expired(dict(emp)):
                return jsonify({
                    'status': 'error',
                    'code': 'TOKEN_EXPIRED',
                    'message': 'This onboarding link has expired. Please request a fresh onboarding link to continue.',
                }), 410

            emp_id = emp['id']
            extracted = extract_employee_document_auto(doc_type, raw_bytes, clean_fn, mime_type)
            try:
                updated_fields = (
                    []
                    if bool(emp.get('onboarding_packet_signed'))
                    else apply_extracted_fields_to_employee(conn, emp_id, doc_type, extracted)
                )
            except ValueError as dup_err:
                conn.rollback()
                if 'DUPLICATE_SSN_DETECTED' in str(dup_err):
                    return jsonify({
                        'status': 'error',
                        'code': 'DUPLICATE_SSN_DETECTED',
                        'message': (
                            'This Social Security Number is already registered to another employee profile. '
                            'Please contact HWB Human Resources at (214) 586-0257.'
                        ),
                    }), 409
                raise
            vault_receipt = deposit_employee_document_vault(
                conn=conn,
                employee_id=emp_id,
                doc_type=doc_type,
                raw_bytes=raw_bytes,
                original_filename=clean_fn,
                mime_type=mime_type,
                expiration_date=extracted.get('state_id_expiration') or None,
                verified_by='Self-Service Auto-Extractor',
                notes=f"Self-service upload ({ ', '.join(updated_fields) })" if updated_fields else 'Self-service upload',
                uploaded_by='employee_onboarding_portal',
                uploaded_ip=signer_ip,
                extracted_metadata=extracted,
            )
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass

            safe_extracted = {
                k: v for k, v in extracted.items()
                if k not in ('ssn_raw', 'direct_deposit_account_raw')
            }
            return jsonify({
                'status': 'success',
                'document_id': vault_receipt['document_id'],
                'document_type': doc_type,
                'file_name': clean_fn,
                'version_number': vault_receipt['version_number'],
                'sha256_checksum': vault_receipt['sha256_checksum'],
                'download_url': f"/onboard/employee/{token.strip()}/download/{vault_receipt['document_id']}",
                'extracted_fields': safe_extracted,
                'extracted': safe_extracted,
                'auto_populated_fields': updated_fields,
                'message': f"{doc_type} saved to your personnel file (v{vault_receipt['version_number']})."
            })
    finally:
        if conn:
            conn.close()


@public_bp.route('/api/v1/employees/onboard/<token>/complete', methods=['POST'])
def api_employee_portal_complete(token: str):
    """
    Finalizes the W-2 Employee Self-Service Onboarding Packet:
    1. Saves verified address, emergency contact, W-4 withholding, State ID, I-9, and Direct Deposit.
    2. Encrypts SSN and Direct Deposit Account with AES-256 Fernet if provided.
    3. Generates locked ReportLab PDF for Job Description & W-2 Packet
       with SHA-256 cryptographic signature certificate and stores it in EmployeeDocuments.
    """
    import hashlib
    from core.security import encrypt_pii, mask_account, mask_ssn
    from core.services.sanitizer import clean_zip, clean_routing_number
    from core.services.security_logger import log_security_event
    from database.schema_engine import ensure_employee_onboarding_schema
    from core.services.employee_doc_extractor import (
        deposit_employee_document_vault,
        generate_signed_w2_onboarding_pdf,
    )

    data = request.get_json(silent=True) or request.form.to_dict() or {}
    signer_ip = extract_client_ip()

    conn = get_db(current_app.config['DATABASE_URL'])
    try:
        ensure_employee_onboarding_schema(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT * FROM "Employees" WHERE onboarding_token = %s LIMIT 1;', (token.strip(),))
            emp = cur.fetchone()
            if not emp:
                return jsonify({'status': 'error', 'message': 'Invalid onboarding link.'}), 404
            if _is_onboarding_token_expired(dict(emp)):
                return jsonify({
                    'status': 'error',
                    'code': 'TOKEN_EXPIRED',
                    'error_code': 'TOKEN_EXPIRED',
                    'message': 'This onboarding link has expired. Please request a fresh onboarding link to submit.',
                }), 410

            if bool(emp.get('onboarding_packet_signed')):
                try:
                    log_security_event(
                        event_category='INTEGRITY_SHIELD',
                        event_action='EMPLOYEE_POST_SIGN_TAMPER_BLOCKED',
                        severity='WARNING',
                        endpoint='/api/v1/employees/onboard/[REDACTED_TOKEN]/complete',
                        details={
                            'employee_id': emp['id'],
                            'employee_number': emp.get('employee_number'),
                        },
                    )
                except Exception:
                    pass
                return jsonify({
                    'status': 'error',
                    'code': 'PACKET_ALREADY_SIGNED_LOCKED',
                    'error_code': 'PACKET_ALREADY_SIGNED_LOCKED',
                    'message': (
                        'Your signed W-2 & Direct Deposit packet is locked for payroll security. '
                        'Please contact HWB Operations at (214) 586-0257 to update banking or tax details.'
                    ),
                }), 403

            emp_id = emp['id']
            first_name = (data.get('first_name') or emp.get('first_name') or '').strip()
            last_name = (data.get('last_name') or emp.get('last_name') or '').strip()
            phone = clean_phone(data.get('phone') or emp.get('phone') or '')
            email = clean_email(data.get('email') or emp.get('email') or '', allow_internal=True) or (data.get('email') or emp.get('email') or '').strip()
            address_street = (data.get('address_street') or emp.get('address_street') or '').strip()
            address_city = clean_city(data.get('address_city') or emp.get('address_city') or '')
            address_state = (data.get('address_state') or emp.get('address_state') or 'TX').strip().upper()[:2]
            address_zip = clean_zip(data.get('address_zip') or emp.get('address_zip') or '')
            emergency_name = (data.get('emergency_contact_name') or emp.get('emergency_contact_name') or '').strip()
            emergency_phone = clean_phone(data.get('emergency_contact_phone') or emp.get('emergency_contact_phone') or '')

            w4_filing_status = (data.get('w4_filing_status') or emp.get('w4_filing_status') or 'Single').strip()
            w4_step2 = str(data.get('w4_step2_multiple_jobs', emp.get('w4_step2_multiple_jobs') or False)).lower() in ('true', '1', 'yes', 'on')
            try:
                w4_step3 = float(data.get('w4_step3_dependents', emp.get('w4_step3_dependents') or 0) or 0)
            except (ValueError, TypeError):
                w4_step3 = 0.0
            try:
                w4_step4c = float(data.get('w4_step4c_extra_withholding', emp.get('w4_step4c_extra_withholding') or 0) or 0)
            except (ValueError, TypeError):
                w4_step4c = 0.0

            state_id_number = (data.get('state_id_number') or emp.get('state_id_number') or '').strip()
            state_id_exp = (data.get('state_id_expiration') or emp.get('state_id_expiration') or None)
            if state_id_exp == '':
                state_id_exp = None
            i9_citizenship = (data.get('i9_citizenship_status') or emp.get('i9_citizenship_status') or 'US Citizen').strip()

            dd_bank = (data.get('direct_deposit_bank') or emp.get('direct_deposit_bank') or '').strip()
            dd_routing = clean_routing_number(data.get('direct_deposit_routing') or emp.get('direct_deposit_routing') or '')

            from core.security import compute_tax_id_hmac
            emp_phone_digits = re.sub(r'\D', '', phone or '')[-10:]
            emp_email_norm = (email or '').strip().lower()
            if len(emp_phone_digits) == 10 or emp_email_norm:
                cur.execute(
                    '''
                    SELECT id, employee_number FROM "Employees"
                    WHERE id <> %s AND (
                        (%s <> '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s)
                        OR (%s <> '' AND LOWER(BTRIM(COALESCE(email, ''))) = %s)
                    )
                    LIMIT 1;
                    ''',
                    (emp_id, emp_phone_digits, emp_phone_digits, emp_email_norm, emp_email_norm),
                )
                dup_emp_contact = cur.fetchone()
                if dup_emp_contact:
                    return jsonify({
                        'status': 'error',
                        'code': 'DUPLICATE_CONTACT_DETECTED',
                        'message': (
                            'That phone number or email address is already linked to another employee profile. '
                            'Please contact HWB Human Resources at (214) 586-0257.'
                        ),
                    }), 409

            ssn_encrypted = emp.get('ssn_encrypted')
            ssn_last_four = emp.get('ssn_last_four')
            ssn_hmac_val = emp.get('ssn_hmac')
            raw_ssn = (
                data.get('ssn')
                or data.get('ssn_plain')
                or data.get('social_security_number')
                or ''
            ).strip()
            if raw_ssn and not raw_ssn.startswith('*') and not raw_ssn.startswith('•'):
                digits = re.sub(r'\D', '', raw_ssn)
                if len(digits) == 9:
                    ssn_hmac_val = compute_tax_id_hmac(digits)
                    if ssn_hmac_val:
                        cur.execute(
                            'SELECT id, employee_number FROM "Employees" '
                            'WHERE ssn_hmac = %s AND id <> %s LIMIT 1;',
                            (ssn_hmac_val, emp_id),
                        )
                        dup_ssn_emp = cur.fetchone()
                        if dup_ssn_emp:
                            return jsonify({
                                'status': 'error',
                                'code': 'DUPLICATE_SSN_DETECTED',
                                'message': (
                                    'This Social Security Number is already registered to an existing employee profile. '
                                    'Please contact HWB Human Resources at (214) 586-0257.'
                                ),
                            }), 409
                    ssn_encrypted = encrypt_pii(f"{digits[:3]}-{digits[3:5]}-{digits[5:]}")
                    ssn_last_four = digits[-4:]

            dd_acc_encrypted = emp.get('direct_deposit_account_encrypted')
            dd_acc_last_four = emp.get('direct_deposit_account_last_four')
            dd_acc_masked = emp.get('direct_deposit_account')
            raw_dda = (data.get('direct_deposit_account') or '').strip()
            if raw_dda and not raw_dda.startswith('•') and not raw_dda.startswith('*'):
                clean_dda = re.sub(r'\s', '', raw_dda)
                if len(clean_dda) >= 4:
                    dd_acc_encrypted = encrypt_pii(clean_dda)
                    dd_acc_last_four = clean_dda[-4:]
                    dd_acc_masked = mask_account(raw_acc=clean_dda)

            signer_name = (data.get('signer_name') or f"{first_name} {last_name}").strip()
            if not signer_name:
                return jsonify({'status': 'error', 'message': 'Electronic signature name is required.'}), 400

            job_pos = None
            if emp.get('job_position_id'):
                cur.execute('SELECT * FROM "JobPositions" WHERE id = %s;', (emp['job_position_id'],))
                job_pos = cur.fetchone()

            now_iso = dt_cls.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            signed_at_display = dt_cls.now(timezone.utc).strftime('%m/%d/%Y %I:%M %p UTC')
            sig_seed = f"{emp_id}:{emp.get('employee_number')}:{signer_name}:{now_iso}:{signer_ip}"
            sig_hash = hashlib.sha256(sig_seed.encode('utf-8')).hexdigest()

            updated_emp_ctx = dict(emp)
            updated_emp_ctx.update({
                'first_name': first_name,
                'last_name': last_name,
                'phone': phone,
                'email': email,
                'address_street': address_street,
                'address_city': address_city,
                'address_state': address_state,
                'address_zip': address_zip,
                'w4_filing_status': w4_filing_status,
                'w4_step2_multiple_jobs': w4_step2,
                'w4_step3_dependents': w4_step3,
                'w4_step4c_extra_withholding': w4_step4c,
                'ssn_last_four': ssn_last_four,
                'state_id_number': state_id_number,
                'state_id_expiration': state_id_exp,
                'i9_citizenship_status': i9_citizenship,
                'direct_deposit_bank': dd_bank,
                'direct_deposit_account_last_four': dd_acc_last_four,
            })

            pdf_bytes = generate_signed_w2_onboarding_pdf(
                employee_record=updated_emp_ctx,
                signer_name=signer_name,
                signer_ip=signer_ip,
                signed_at_iso=now_iso,
                signature_hash=sig_hash,
                job_position=dict(job_pos) if job_pos else None,
            )

            emp_num = emp.get('employee_number') or f"HWB-EMP-{emp_id}"
            vault_receipt = deposit_employee_document_vault(
                conn=conn,
                employee_id=emp_id,
                doc_type='ISO 9001 Job Description & W-2 Packet',
                raw_bytes=pdf_bytes,
                original_filename=f"{emp_num}_W2_Onboarding_Packet_Signed.pdf",
                mime_type='application/pdf',
                verified_by='Self-Service E-Signature Engine',
                notes=f"Signed by {signer_name} | SHA-256: {sig_hash[:16]}...",
                uploaded_by=signer_name,
                uploaded_ip=signer_ip,
            )

            cur.execute(
                '''
                UPDATE "Employees"
                SET first_name = %s,
                    last_name = %s,
                    phone = %s,
                    email = %s,
                    address_street = %s,
                    address_city = %s,
                    address_state = %s,
                    address_zip = %s,
                    emergency_contact_name = %s,
                    emergency_contact_phone = %s,
                    w4_filing_status = %s,
                    w4_step2_multiple_jobs = %s,
                    w4_step3_dependents = %s,
                    w4_step4c_extra_withholding = %s,
                    state_id_number = %s,
                    state_id_expiration = COALESCE(%s::date, state_id_expiration),
                    i9_citizenship_status = %s,
                    i9_verification_date = COALESCE(i9_verification_date, CURRENT_DATE),
                    direct_deposit_bank = %s,
                    direct_deposit_routing = %s,
                    direct_deposit_account = %s,
                    direct_deposit_account_encrypted = %s,
                    direct_deposit_account_last_four = %s,
                    ssn_encrypted = %s,
                    ssn_last_four = %s,
                    ssn_hmac = COALESCE(%s, ssn_hmac),
                    job_description_acknowledged_at = CURRENT_TIMESTAMP,
                    onboarding_packet_signed = TRUE,
                    onboarding_signer_name = %s,
                    onboarding_signed_at = CURRENT_TIMESTAMP,
                    onboarding_signer_ip = %s,
                    onboarding_signature_hash = %s,
                    onboarding_packet_file_url = %s,
                    onboarding_status = 'Active',
                    onboarding_completed_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s;
                ''',
                (
                    first_name, last_name, phone, email,
                    address_street, address_city, address_state, address_zip,
                    emergency_name, emergency_phone,
                    w4_filing_status, w4_step2, w4_step3, w4_step4c,
                    state_id_number, state_id_exp, i9_citizenship,
                    dd_bank, dd_routing, dd_acc_masked, dd_acc_encrypted, dd_acc_last_four,
                    ssn_encrypted, ssn_last_four, ssn_hmac_val,
                    signer_name, signer_ip, sig_hash, vault_receipt['file_key'],
                    emp_id,
                ),
            )

            disclosure_text_w2 = (
                'W-2 Employee Onboarding, IRS Form W-4 Withholding, Form I-9 Attestation, '
                'Direct Deposit Authorization & Official Job Description Electronic Signature'
            )
            log_security_event(
                event_category='CONSENT_LEDGER',
                event_action='W2_EMPLOYEE_ONBOARDING_SIGNED',
                severity='INFO',
                ip_address=signer_ip,
                user_agent=request.headers.get('User-Agent', ''),
                endpoint=request.path,
                http_method='POST',
                status_code=200,
                details={
                    'form_name': 'w2_employee_onboarding_portal',
                    'email': email,
                    'phone': phone,
                    'employee_id': emp_id,
                    'employee_number': emp_num,
                    'signer_name': signer_name,
                    'signature_hash': sig_hash,
                    'document_id': vault_receipt['document_id'],
                    'esign_consent': True,
                    'terms_privacy_consent': True,
                    'w4_direct_deposit_attestation': True,
                    'policy_version': 'TERMS-v2.4.0|PRIVACY-v2.5.0',
                    'disclosure_sha256': hashlib.sha256(disclosure_text_w2.encode('utf-8')).hexdigest(),
                },
            )

            cur.execute(
                '''
                INSERT INTO "GlobalActivities" (parent_id, parent_type, activity_type, description, timestamp)
                VALUES (%s, 'Employee', 'W-2 Onboarding Completed', %s, CURRENT_TIMESTAMP);
                ''',
                (
                    emp_id,
                    f"W-2 Employee {first_name} {last_name} ({emp_num}) completed self-service onboarding & signed Job Description PDF (SHA-256: {sig_hash[:12]}...).",
                ),
            )
            conn.commit()
            try:
                from blueprints.operations import invalidate_operations_caches
                invalidate_operations_caches()
            except Exception:
                pass

            try:
                from core.services.notification_service import send_employee_onboarding_completed_notifications
                send_employee_onboarding_completed_notifications({
                    'id': emp_id,
                    'employee_number': emp_num,
                    'first_name': first_name,
                    'last_name': last_name,
                    'email': email,
                    'phone': phone,
                    'primary_role': emp.get('primary_role') or 'Commercial Cleaning Technician',
                    'address_street': address_street,
                    'address_city': address_city,
                    'address_state': address_state,
                    'address_zip': address_zip,
                    'w4_filing_status': w4_filing_status,
                    'direct_deposit_bank': dd_bank,
                    'signer_name': signer_name,
                    'onboarding_token': token.strip(),
                })
            except Exception as notify_err:
                current_app.logger.warning(f"[W2_ONBOARD_NOTIFY_WARN] {notify_err}")

            ssn_masked_out = mask_ssn(last_four=ssn_last_four) if ssn_last_four else 'Pending SSN'
            dd_masked_out = mask_account(last_four=dd_acc_last_four) if dd_acc_last_four else (dd_acc_masked or 'Not Provided')

            return jsonify({
                'status': 'success',
                'employee_id': emp_id,
                'employee_number': emp_num,
                'document_id': vault_receipt['document_id'],
                'signer_name': signer_name,
                'receipt_timestamp': signed_at_display,
                'onboarding_status': 'Active',
                'signature_hash': sig_hash,
                'address_street': address_street,
                'address_city': address_city,
                'address_state': address_state,
                'address_zip': address_zip,
                'emergency_contact_name': emergency_name,
                'emergency_contact_phone': emergency_phone,
                'w4_filing_status': w4_filing_status,
                'w4_step2_multiple_jobs': w4_step2,
                'ssn_masked': ssn_masked_out,
                'direct_deposit_bank': dd_bank or 'Standard Payroll',
                'direct_deposit_account_masked': dd_masked_out,
                'i9_citizenship_status': i9_citizenship,
                'download_packet_url': f"/onboard/employee/{token.strip()}/download-packet",
                'message': f"Welcome aboard, {first_name}! Your W-2 onboarding packet and signed Job Description have been recorded under {emp_num}."
            })
    except Exception as err:
        conn.rollback()
        current_app.logger.error(f"[SUBCONTRACTOR_SUBMIT_ERROR] {err}")
        return jsonify({'status': 'error', 'message': 'Unable to complete onboarding submission. Please verify your entries and try again.'}), 500
    finally:
        if conn:
            conn.close()


@public_bp.route('/sw.js', methods=['GET'], endpoint='service_worker')
def service_worker():
    """Serves PWA service worker with root scope."""
    return send_from_directory(current_app.static_folder, 'sw.js', mimetype='application/javascript')

@public_bp.route('/manifest.json', methods=['GET'], endpoint='pwa_manifest')
def pwa_manifest():
    """Serves PWA web app manifest."""
    return send_from_directory(current_app.static_folder, 'manifest.json', mimetype='application/json')


def _resolve_booking_token_context(conn, tracking_token: str = None) -> dict:
    """Resolves pre-filled facility and Director context from a campaign tracking_token."""
    ctx = {
        'tracking_token': (tracking_token or '').strip(),
        'recipient_id': None,
        'campaign_id': None,
        'lead_id': None,
        'facility_name': '',
        'contact_name': '',
        'contact_email': '',
        'contact_phone': '',
        'address': '',
        'city': '',
        'state': 'TX',
        'zipcode': '',
        'sqf': 0,
        'preferred_date': '',
        'preferred_time': '',
        'walkthrough_event_id': '',
        'walkthrough_conductor_email': '',
        'conductor_name': 'Humberto Dominguez',
    }
    tok = (tracking_token or '').strip()
    if tok.upper().startswith('TEST-'):
        ctx['facility_name'] = 'Primrose School of Windsong Ranch (Test Preview)'
        ctx['contact_name'] = 'Humberto Dominguez'
        ctx['contact_email'] = 'humbertoed@gmail.com'
        ctx['contact_phone'] = '(214) 586-0257'
        ctx['address'] = '1050 Gee Rd'
        ctx['city'] = 'Prosper'
        ctx['state'] = 'TX'
        ctx['zipcode'] = '75078'
        ctx['sqf'] = 15200
        return ctx
    if not tok or not conn:
        return ctx

    with conn.cursor() as cur:
        cur.execute('''
            SELECT cr.id AS recipient_id, cr.campaign_id, cr.lead_id, cr.recipient_email,
                   cr.recipient_name, cr.facility_name, cr.city AS cr_city, cr.sqf AS cr_sqf,
                   l.center_name, l.director, l.decision_maker, l.email AS lead_email,
                   l.phone AS lead_phone, l.address, l.city AS lead_city, l.state, l.zipcode,
                   l.sqf AS lead_sqf, l.preferred_date, l.preferred_time,
                   l.walkthrough_event_id, l.walkthrough_conductor_email
            FROM "CampaignRecipients" cr
            LEFT JOIN "Leads" l ON cr.lead_id = l.id
            WHERE cr.tracking_token = %s
            LIMIT 1;
        ''', (tok,))
        row = cur.fetchone()
        if row:
            r_dict = dict(row) if hasattr(row, 'keys') else {}
            ctx['recipient_id'] = r_dict.get('recipient_id')
            ctx['campaign_id'] = r_dict.get('campaign_id')
            ctx['lead_id'] = r_dict.get('lead_id')
            ctx['facility_name'] = (r_dict.get('center_name') or r_dict.get('facility_name') or '').strip()
            raw_contact = (r_dict.get('decision_maker') or r_dict.get('director') or r_dict.get('recipient_name') or '').strip()
            if raw_contact.lower() in ('facility director', 'director', 'owner', 'none', 'unknown', '--'):
                raw_contact = ''
            ctx['contact_name'] = raw_contact
            ctx['contact_email'] = (r_dict.get('recipient_email') or r_dict.get('lead_email') or '').strip()
            ctx['contact_phone'] = (r_dict.get('lead_phone') or '').strip()
            ctx['address'] = (r_dict.get('address') or '').strip()
            ctx['city'] = (r_dict.get('lead_city') or r_dict.get('cr_city') or '').strip()
            ctx['state'] = (r_dict.get('state') or 'TX').strip() or 'TX'
            ctx['zipcode'] = (r_dict.get('zipcode') or '').strip()
            ctx['sqf'] = int(r_dict.get('lead_sqf') or r_dict.get('cr_sqf') or 0)
            ctx['preferred_date'] = str(r_dict.get('preferred_date') or '').strip()[:10]
            ctx['preferred_time'] = str(r_dict.get('preferred_time') or '').strip()
            ctx['walkthrough_event_id'] = str(r_dict.get('walkthrough_event_id') or '').strip()
            ctx['walkthrough_conductor_email'] = str(r_dict.get('walkthrough_conductor_email') or '').strip()
            return ctx

        cur.execute('''
            SELECT po.recipient, po.recipient_id, po.campaign_id,
                   l.id AS lead_id, l.center_name, l.director, l.decision_maker,
                   l.phone, l.address, l.city, l.state, l.zipcode, l.sqf,
                   l.preferred_date, l.preferred_time, l.walkthrough_event_id, l.walkthrough_conductor_email
            FROM "PendingOutbox" po
            LEFT JOIN "Leads" l ON po.recipient_id = l.id
            WHERE po.tracking_token = %s
            LIMIT 1;
        ''', (tok,))
        po_row = cur.fetchone()
        if po_row:
            p_dict = dict(po_row) if hasattr(po_row, 'keys') else {}
            ctx['campaign_id'] = p_dict.get('campaign_id')
            ctx['lead_id'] = p_dict.get('lead_id') or p_dict.get('recipient_id')
            ctx['facility_name'] = (p_dict.get('center_name') or '').strip()
            ctx['contact_name'] = (p_dict.get('decision_maker') or p_dict.get('director') or '').strip()
            ctx['contact_email'] = (p_dict.get('recipient') or '').strip()
            ctx['contact_phone'] = (p_dict.get('phone') or '').strip()
            ctx['address'] = (p_dict.get('address') or '').strip()
            ctx['city'] = (p_dict.get('city') or '').strip()
            ctx['state'] = (p_dict.get('state') or 'TX').strip() or 'TX'
            ctx['zipcode'] = (p_dict.get('zipcode') or '').strip()
            ctx['sqf'] = int(p_dict.get('sqf') or 0)
            ctx['preferred_date'] = str(p_dict.get('preferred_date') or '').strip()[:10]
            ctx['preferred_time'] = str(p_dict.get('preferred_time') or '').strip()
            ctx['walkthrough_event_id'] = str(p_dict.get('walkthrough_event_id') or '').strip()
            ctx['walkthrough_conductor_email'] = str(p_dict.get('walkthrough_conductor_email') or '').strip()
    return ctx


@public_bp.route('/book/<tracking_token>', methods=['GET'], endpoint='book_walkthrough_token')
@public_bp.route('/book', methods=['GET'], endpoint='book_walkthrough_direct')
def book_walkthrough(tracking_token: str = None):
    """HWB-branded 2-tap commercial walkthrough scheduler backed by live Outlook availability."""
    from flask import make_response
    conn = None
    ctx = {
        'tracking_token': (tracking_token or '').strip(),
        'facility_name': '',
        'contact_name': '',
        'contact_email': '',
        'contact_phone': '',
        'address': '',
        'city': '',
        'state': 'TX',
        'zipcode': '',
        'sqf': 0,
        'preferred_date': '',
        'preferred_time': '',
        'conductor_name': 'Humberto Dominguez',
    }
    try:
        conn = get_db(current_app.config.get('DATABASE_URL'))
        ctx = _resolve_booking_token_context(conn, tracking_token=tracking_token)
    except Exception as exc:
        current_app.logger.warning(f"[BOOK_WALKTHROUGH] Context lookup warning: {exc}")
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass

    resp = make_response(render_template('book_walkthrough.html', booking_ctx=ctx))
    resp.headers['X-Robots-Tag'] = 'noindex, nofollow'
    return resp


@public_bp.route('/api/v1/public/walkthrough-slots/<tracking_token>', methods=['GET'])
@public_bp.route('/api/v1/public/walkthrough-slots', methods=['GET'])
@rate_limit(limit=30, period_seconds=60, scope="public_walkthrough_slots")
def api_public_walkthrough_slots(tracking_token: str = None):
    """Returns privacy-safe 5-weekday walkthrough slots with 1-hour DFW travel buffer."""
    from core.services.calendar_service import get_walkthrough_availability
    start_date_str = (request.args.get('start_date') or '').strip()[:10] or None
    conn = None
    try:
        conn = get_db(current_app.config.get('DATABASE_URL'))
        ctx = _resolve_booking_token_context(conn, tracking_token=tracking_token)
        target_city = (request.args.get('city') or ctx.get('city') or '').strip()
        payload = get_walkthrough_availability(
            conn=conn,
            start_date_str=start_date_str,
            days_count=5,
            conductor='Humberto Dominguez',
            target_city=target_city,
            exclude_lead_id=ctx.get('lead_id'),
        )
        # Strip internal calendar_source detail for public privacy hygiene
        public_days = []
        for d in payload.get('days', []):
            public_days.append({
                'date': d.get('date'),
                'weekday_short': d.get('weekday_short'),
                'month_day': d.get('month_day'),
                'open_count': d.get('open_count'),
                'route_match_city': d.get('route_match_city'),
                'slots': [
                    {
                        'time_12h': s.get('time_12h'),
                        'end_12h': s.get('end_12h'),
                        'available': bool(s.get('available')),
                        'route_match': bool(s.get('route_match')),
                        'label': 'Nearby Route' if s.get('route_match') else ('Open' if s.get('available') else 'Unavailable'),
                    }
                    for s in d.get('slots', [])
                ],
            })
        return jsonify({
            'status': 'success',
            'bookable_window': payload.get('bookable_window', 'Mon–Fri, 9:00 AM – 4:00 PM CT'),
            'duration_minutes': 15,
            'prev_start_date': payload.get('prev_start_date'),
            'next_start_date': payload.get('next_start_date'),
            'can_go_prev': bool(payload.get('can_go_prev')),
            'days': public_days,
        }), 200
    except Exception as exc:
        current_app.logger.error(f"[PUBLIC_SLOTS_ERROR] {exc}")
        return jsonify({'status': 'error', 'message': 'Unable to load calendar availability right now. Please call (214) 586-0257.'}), 500
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _build_walkthrough_receipt_html(
    facility_name: str,
    contact_name: str,
    friendly_date: str,
    pref_time: str,
    loc_text: str,
    visit_notes: str = '',
    reschedule_url: str = '',
    was_reschedule: bool = False,
) -> str:
    """Renders a clean, client-facing HWB walkthrough confirmation receipt email."""
    import html as _html
    parts = (contact_name or '').replace(',', ' ').split()
    first_name = parts[0] if parts else 'there'
    if first_name.lower().rstrip('.') in ('mr', 'mrs', 'ms', 'miss', 'dr') and len(parts) > 1:
        first_name = parts[1]

    safe_fac = _html.escape(facility_name or 'your facility')
    safe_first = _html.escape(first_name)
    safe_date = _html.escape(friendly_date)
    safe_time = _html.escape(pref_time)
    safe_loc = _html.escape(loc_text)
    safe_notes = _html.escape(visit_notes) if (visit_notes or '').strip() else ''
    heading_txt = 'Walkthrough Time Updated' if was_reschedule else '15-Minute Walkthrough Confirmed'

    notes_row = (
        f'<tr><td style="padding: 8px 0; color: #64748b; font-weight: 600; vertical-align: top;">Check-In Notes:</td>'
        f'<td style="padding: 8px 0; color: #0f172a;">{safe_notes}</td></tr>'
        if safe_notes
        else ''
    )
    resched_block = (
        f'<div style="margin-top: 22px;">'
        f'<a href="{_html.escape(reschedule_url)}" style="display: inline-block; background: #ffffff; color: #1d4ed8; '
        f'border: 1.5px solid #93c5fd; padding: 9px 18px; border-radius: 6px; font-weight: 700; font-size: 14px; text-decoration: none;">'
        f'Need Another Time? Reschedule Here</a></div>'
        if reschedule_url
        else ''
    )

    return f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; max-width: 640px; margin: 0 auto; background: #ffffff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 28px 32px; color: #1e293b;">
        <div style="border-bottom: 2px solid #0f172a; padding-bottom: 14px; margin-bottom: 20px;">
            <div style="font-size: 16px; font-weight: 800; color: #0f172a; letter-spacing: -0.01em;">HWB CLEANING SERVICES LLC</div>
            <div style="font-size: 12px; color: #64748b; margin-top: 2px;">Commercial &amp; Childcare Facility Cleaning · (214) 586-0257 · www.hwbcleaning.com</div>
        </div>

        <div style="display: inline-block; background: #ecfdf5; color: #065f46; border: 1px solid #6ee7b7; border-radius: 6px; padding: 4px 10px; font-size: 12px; font-weight: 700; margin-bottom: 12px;">
            {heading_txt}
        </div>

        <p style="font-size: 15px; line-height: 1.6; margin: 0 0 14px 0;">Hi {safe_first},</p>
        <p style="font-size: 15px; line-height: 1.6; margin: 0 0 18px 0;">
            Thank you for scheduling a brief, no-obligation walkthrough for <strong>{safe_fac}</strong>. A calendar invitation has been sent separately, and your appointment details are confirmed below:
        </p>

        <table role="presentation" style="width: 100%; border-collapse: collapse; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px 16px; font-size: 14px;">
            <tbody>
                <tr>
                    <td style="padding: 10px 14px; color: #64748b; font-weight: 600; width: 155px; border-bottom: 1px solid #e2e8f0;">Date &amp; Time:</td>
                    <td style="padding: 10px 14px; color: #0f172a; font-weight: 700; border-bottom: 1px solid #e2e8f0;">{safe_date} at {safe_time} CT (15 Minutes)</td>
                </tr>
                <tr>
                    <td style="padding: 10px 14px; color: #64748b; font-weight: 600; border-bottom: 1px solid #e2e8f0;">Location:</td>
                    <td style="padding: 10px 14px; color: #0f172a; border-bottom: 1px solid #e2e8f0;">{safe_fac}<br /><span style="color: #475569; font-size: 13px;">{safe_loc}</span></td>
                </tr>
                <tr>
                    <td style="padding: 10px 14px; color: #64748b; font-weight: 600; border-bottom: 1px solid #e2e8f0; vertical-align: top;">Front-Desk Check-In:</td>
                    <td style="padding: 10px 14px; color: #0f172a; border-bottom: 1px solid #e2e8f0;">
                        <strong>Humberto Dominguez</strong> (Owner &amp; Operator)<br />
                        <span style="color: #475569; font-size: 13px;">Will check in at the front desk with photo ID · Direct: (214) 586-0257</span>
                    </td>
                </tr>
                {notes_row}
            </tbody>
        </table>

        {resched_block}

        <p style="font-size: 14px; line-height: 1.6; color: #334155; margin: 22px 0 0 0;">
            Looking forward to meeting briefly and preparing a clear written backup quote for your files.<br /><br />
            Sincerely,<br />
            <strong>Humberto Dominguez</strong><br />
            Owner &amp; Operator | HWB Cleaning Services LLC<br />
            (214) 586-0257 | sales@hwbcleaning.com
        </p>
    </div>
    """


@public_bp.route('/api/v1/public/walkthrough-book/<tracking_token>', methods=['POST'])
@public_bp.route('/api/v1/public/walkthrough-book', methods=['POST'])
@rate_limit(limit=10, period_seconds=60, scope="public_walkthrough_book")
def api_public_walkthrough_book(tracking_token: str = None):
    """
    Confirms an on-site walkthrough slot, writes directly to Microsoft Outlook Calendar
    with a 1-hour DFW travel buffer, updates Leads & CampaignRecipients, and increments walkthroughs_booked.
    """
    import hashlib
    import uuid
    from core.services.calendar_service import check_walkthrough_slot_conflict
    from core.services.notification_service import _is_testing_mode
    from blueprints.crm_api import (
        _sync_facility_outlook_invite,
        _format_time_12h_label,
        sync_campaign_telemetry_counts,
    )

    data = request.get_json(silent=True) or {}
    # Honeypot bot check
    if (data.get('website_url_hp') or '').strip():
        return jsonify({'status': 'success', 'message': 'Appointment received.'}), 200

    pref_date = str(data.get('preferred_date') or '').strip()[:10]
    raw_time = str(data.get('preferred_time') or '').strip()
    pref_time = _format_time_12h_label(raw_time) if raw_time else ''
    if not pref_date or not pref_time:
        return jsonify({'status': 'error', 'message': 'Please select an available date and time slot.'}), 400

    conn = None
    try:
        conn = get_db(current_app.config.get('DATABASE_URL'))
        ctx = _resolve_booking_token_context(conn, tracking_token=tracking_token)

        has_locked_ctx = bool(ctx.get('facility_name') and ctx.get('contact_email'))
        if has_locked_ctx:
            # Lock CRM details on tokenized campaign links; allow visitor to submit notes & slot only
            facility_name = ctx['facility_name'][:160]
            contact_name = (ctx.get('contact_name') or 'Facility Director').strip()[:120]
            raw_email = ctx['contact_email'].strip()
            contact_email = clean_email(raw_email) or raw_email.lower()
            raw_phone = (ctx.get('contact_phone') or '').strip()
            contact_phone = clean_phone(raw_phone) or raw_phone
            address_val = (ctx.get('address') or '').strip()[:180]
            city_val = (ctx.get('city') or '').strip()[:80]
        else:
            facility_name = (data.get('facility_name') or ctx.get('facility_name') or '').strip()[:160]
            contact_name = (data.get('contact_name') or ctx.get('contact_name') or '').strip()[:120]
            raw_email = (data.get('contact_email') or ctx.get('contact_email') or '').strip()
            contact_email = clean_email(raw_email) or raw_email.lower()
            raw_phone = (data.get('contact_phone') or ctx.get('contact_phone') or '').strip()
            contact_phone = clean_phone(raw_phone) or raw_phone
            address_val = (data.get('address') or ctx.get('address') or '').strip()[:180]
            city_val = (data.get('city') or ctx.get('city') or '').strip()[:80]
        visit_notes = (data.get('visit_notes') or '').strip()[:500]
        sms_consent = bool(data.get('sms_consent', False))

        if not facility_name:
            return jsonify({'status': 'error', 'message': 'Please enter your school or facility name.'}), 400
        if not contact_name:
            return jsonify({'status': 'error', 'message': 'Please enter a point-of-contact name.'}), 400
        if not contact_email or '@' not in contact_email:
            return jsonify({'status': 'error', 'message': 'Please enter a valid work email address for the calendar invite.'}), 400
        if raw_phone and not is_valid_nanp_phone(raw_phone):
            return jsonify({'status': 'error', 'message': 'Please enter a valid 10-digit North American phone number.'}), 400

        lead_id = ctx.get('lead_id')
        slot_ok, conflict_reason = check_walkthrough_slot_conflict(
            conn=conn,
            preferred_date=pref_date,
            preferred_time=pref_time,
            conductor='Humberto Dominguez',
            exclude_lead_id=lead_id,
        )
        if not slot_ok:
            return jsonify({
                'status': 'error',
                'code': 'SLOT_UNAVAILABLE',
                'message': conflict_reason or 'That time slot was just taken. Please pick another open time.',
            }), 409

        loc_parts = [p for p in [address_val, city_val, ctx.get('state') or 'TX', ctx.get('zipcode') or ''] if p]
        loc_text = ', '.join(loc_parts) if loc_parts else 'DFW Metroplex, TX'

        if _is_testing_mode():
            saved_ev_id = ctx.get('walkthrough_event_id') or f"test-outlook-evt-{uuid.uuid4().hex[:10]}"
            saved_cond_mb = 'hdominguez@hwbcleaning.com'
            was_reschedule = bool(ctx.get('preferred_date'))
        else:
            saved_ev_id, saved_cond_mb, _, was_reschedule = _sync_facility_outlook_invite(
                facility_name=facility_name,
                location_text=loc_text,
                pref_date=pref_date,
                pref_time=pref_time,
                conductor='Humberto Dominguez',
                host_name=contact_name,
                host_phone=contact_phone,
                host_email=contact_email,
                sqf_val=int(ctx.get('sqf') or 0),
                notes_text=visit_notes,
                existing_event_id=ctx.get('walkthrough_event_id') or '',
                existing_conductor_email=ctx.get('walkthrough_conductor_email') or '',
                subject_prefix='Facility Walkthrough & Backup Quote',
                actor_name='Online Walkthrough Scheduler',
                duration_minutes=15,
                include_internal_sqf=False,
            )
            if not saved_ev_id:
                saved_ev_id = f"crm-wt-{uuid.uuid4().hex[:10]}"

        is_test_proof_tok = bool((tracking_token or '').strip().upper().startswith('TEST-'))
        with conn.cursor() as cur:
            if not lead_id and not is_test_proof_tok:
                cur.execute(
                    'SELECT id FROM "Leads" WHERE LOWER(TRIM(email)) = LOWER(TRIM(%s)) AND COALESCE(is_duplicate, FALSE) = FALSE ORDER BY id ASC LIMIT 1;',
                    (contact_email,),
                )
                found_l = cur.fetchone()
                if found_l:
                    lead_id = found_l['id'] if isinstance(found_l, dict) else found_l[0]

            if lead_id:
                note_line = f"[ONLINE WALKTHROUGH {'RESCHEDULED' if was_reschedule else 'BOOKED'}]: {pref_date} at {pref_time} with {contact_name}"
                if visit_notes:
                    note_line += f" — Notes: {visit_notes}"
                cur.execute('''
                    UPDATE "Leads"
                    SET center_name = COALESCE(NULLIF(%s, ''), center_name),
                        decision_maker = COALESCE(NULLIF(%s, ''), decision_maker),
                        email = COALESCE(NULLIF(%s, ''), email),
                        phone = COALESCE(NULLIF(%s, ''), phone),
                        address = COALESCE(NULLIF(%s, ''), address),
                        city = COALESCE(NULLIF(%s, ''), city),
                        preferred_date = %s,
                        preferred_time = %s,
                        next_action_date = %s,
                        walkthrough_event_id = %s,
                        walkthrough_conductor_email = %s,
                        status = CASE WHEN status IN ('Completed', 'ARCHIVED') THEN status ELSE 'Qualified' END,
                        priority_level = 'High',
                        engaged_at = COALESCE(engaged_at, CURRENT_TIMESTAMP),
                        qualified_at = COALESCE(qualified_at, CURRENT_TIMESTAMP),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                ''', (
                    facility_name, contact_name, contact_email, contact_phone,
                    address_val, city_val, pref_date, pref_time, pref_date,
                    saved_ev_id, saved_cond_mb, lead_id,
                ))
            elif not is_test_proof_tok:
                cur.execute('''
                    INSERT INTO "Leads" (
                        center_name, decision_maker, email, phone, address, city, state,
                        status, priority_level, lead_source, preferred_date, preferred_time,
                        next_action_date, walkthrough_event_id, walkthrough_conductor_email,
                        is_commercial, notes
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, 'TX',
                        'Qualified', 'High', 'Online Walkthrough Scheduler', %s, %s,
                        %s, %s, %s, TRUE, %s
                    ) RETURNING id;
                ''', (
                    facility_name, contact_name, contact_email, contact_phone,
                    address_val, city_val or 'DFW Metroplex', pref_date, pref_time,
                    pref_date, saved_ev_id, saved_cond_mb, visit_notes or None,
                ))
                ins_r = cur.fetchone()
                lead_id = ins_r['id'] if isinstance(ins_r, dict) else ins_r[0]

            camp_id = ctx.get('campaign_id')
            if tracking_token and not is_test_proof_tok:
                cur.execute('''
                    UPDATE "CampaignRecipients"
                    SET status = 'WALKTHROUGH_BOOKED',
                        clicked_at = COALESCE(clicked_at, CURRENT_TIMESTAMP),
                        click_count = GREATEST(COALESCE(click_count, 0), 1),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE tracking_token = %s
                    RETURNING campaign_id;
                ''', (tracking_token.strip(),))
                cr_ret = cur.fetchone()
                if cr_ret:
                    camp_id = (cr_ret['campaign_id'] if isinstance(cr_ret, dict) else cr_ret[0]) or camp_id

            if camp_id:
                sync_campaign_telemetry_counts(cur, int(camp_id))

            if lead_id:
                act_desc = (
                    f"🎉 Walkthrough {'Rescheduled' if was_reschedule else 'Booked'} online by {contact_name} "
                    f"({contact_email}) for {pref_date} at {pref_time} CT."
                )
                if visit_notes:
                    act_desc += f" Facility Notes: {visit_notes}"
                cur.execute('''
                    INSERT INTO "GlobalActivities" (
                        parent_id, parent_type, activity_type, outcome, description,
                        created_by_name, follow_up_date, follow_up_action, task_status
                    ) VALUES (
                        %s, 'Lead', 'Walkthrough Booked', 'Walkthrough Booked', %s,
                        %s, %s, 'On-Site Walkthrough', 'OPEN'
                    );
                ''', (lead_id, act_desc, contact_name, pref_date))

        conn.commit()

        # Record consent receipt
        try:
            disclosure_txt = (
                "Optional: Send appointment reminders by text message to the phone number above. "
                "Consent is not required to book. Message and data rates may apply; reply STOP to opt out."
            )
            log_security_event(
                event_category='CONSENT_LEDGER',
                event_action='WALKTHROUGH_BOOKING_RECORDED',
                severity='INFO',
                endpoint=request.path,
                http_method='POST',
                status_code=200,
                details={
                    'lead_id': lead_id,
                    'email': contact_email,
                    'phone_provided': bool(contact_phone),
                    'tcpa_affirmative_opt_in': sms_consent,
                    'preferred_date': pref_date,
                    'preferred_time': pref_time,
                    'disclosure_sha256': hashlib.sha256(disclosure_txt.encode('utf-8')).hexdigest(),
                },
            )
        except Exception:
            pass

        try:
            parsed_d = datetime.strptime(pref_date, '%Y-%m-%d')
            friendly_date = parsed_d.strftime('%A, %B %d, %Y').replace(' 0', ' ')
        except Exception:
            friendly_date = pref_date

        if not _is_testing_mode():
            try:
                from core.services.email_service import transmit_email
                host_origin = request.host_url.rstrip('/') if request.host_url else 'https://www.hwbcleaning.com'
                resched_link = f"{host_origin}/book/{tracking_token.strip()}" if tracking_token else f"{host_origin}/book"
                receipt_subj = (
                    f"{'Updated' if was_reschedule else 'Confirmed'}: 15-Minute Walkthrough — "
                    f"{facility_name} ({friendly_date} at {pref_time} CT)"
                )
                receipt_html = _build_walkthrough_receipt_html(
                    facility_name=facility_name,
                    contact_name=contact_name,
                    friendly_date=friendly_date,
                    pref_time=pref_time,
                    loc_text=loc_text,
                    visit_notes=visit_notes,
                    reschedule_url=resched_link,
                    was_reschedule=bool(was_reschedule),
                )
                transmit_email(
                    contact_email,
                    receipt_subj,
                    receipt_html,
                    stream_type='transactional',
                    sender_name='Humberto Dominguez — HWB Cleaning Services',
                )
            except Exception as rec_err:
                current_app.logger.warning(f"[WALKTHROUGH_RECEIPT_WARN] {rec_err}")

            try:
                tg_tok = os.environ.get('TELEGRAM_BOT_TOKEN')
                ceo_cid = os.environ.get('TELEGRAM_CHAT_ID', '8564340073').split(',')[0].strip()
                if tg_tok and ceo_cid:
                    requests.post(
                        f"https://api.telegram.org/bot{tg_tok}/sendMessage",
                        json={
                            "chat_id": int(ceo_cid),
                            "text": (
                                f"🎉 *WALKTHROUGH APPOINTMENT {'RESCHEDULED' if was_reschedule else 'BOOKED'}*\n"
                                f"━━━━━━━━━━━━━━━━━━━━━\n"
                                f"• *Facility:* {facility_name}\n"
                                f"• *Contact:* {contact_name} (`{contact_phone or 'No phone'}`)\n"
                                f"• *Email:* `{contact_email}`\n"
                                f"• *When:* `{pref_date}` at `{pref_time} CT` (15 min)\n"
                                f"• *Address:* {loc_text}"
                                + (f"\n• *Notes:* {visit_notes}" if visit_notes else "")
                            ),
                            "parse_mode": "Markdown",
                            "disable_web_page_preview": True,
                        },
                        timeout=4,
                    )
            except Exception:
                pass

        return jsonify({
            'status': 'success',
            'rescheduled': bool(was_reschedule),
            'lead_id': lead_id,
            'facility_name': facility_name,
            'contact_name': contact_name,
            'contact_email': contact_email,
            'preferred_date': pref_date,
            'preferred_time': pref_time,
            'message': f"Confirmed for {friendly_date} at {pref_time} Central Time. Both your calendar invitation and confirmation receipt have been sent to {contact_email}.",
        }), 200
    except Exception as exc:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        current_app.logger.error(f"[PUBLIC_BOOK_ERROR] {exc}")
        return jsonify({'status': 'error', 'message': 'Unable to confirm appointment right now. Please call (214) 586-0257.'}), 500
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


